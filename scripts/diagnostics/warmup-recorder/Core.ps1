# Windows PowerShell 5.1 compatible. Never emit raw log lines, HTTP bodies,
# process command lines, account records, environment variables or full paths.
Set-StrictMode -Version 2
$ErrorActionPreference = 'Stop'
$script:Utf8 = New-Object System.Text.UTF8Encoding($false)

function Get-UtcStamp { [DateTime]::UtcNow.ToString('o') }
function Write-JsonFile($Path, $Value) {
    [IO.File]::WriteAllText($Path, (ConvertTo-Json -InputObject $Value -Depth 10), $script:Utf8)
}
function Write-Record($Directory, $File, $Value) {
    [IO.File]::AppendAllText((Join-Path $Directory $File), ((ConvertTo-Json -InputObject $Value -Depth 8 -Compress) + "`n"), $script:Utf8)
}
function Export-RecorderSession([string]$Directory) {
    Add-Type -AssemblyName System.IO.Compression
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $destination=$Directory+'.zip'
    # CreateNew prevents overwriting a previous report. Never zip the directory
    # recursively: local options contain paths and are deliberately excluded.
    $stream=[IO.File]::Open($destination,[IO.FileMode]::CreateNew,[IO.FileAccess]::ReadWrite,[IO.FileShare]::None)
    $archive=$null; $complete=$false
    try {
        $archive=New-Object IO.Compression.ZipArchive($stream,[IO.Compression.ZipArchiveMode]::Create,$true)
        foreach ($name in @('environment.json','samples.jsonl','probes.jsonl','events.jsonl','status.json','finished.json','SUMMARY.txt')) {
            $file=Join-Path $Directory $name
            if (Test-Path -LiteralPath $file -PathType Leaf) {
                [void][IO.Compression.ZipFileExtensions]::CreateEntryFromFile($archive,$file,$name,[IO.Compression.CompressionLevel]::Optimal)
            }
        }
        $archive.Dispose(); $archive=$null; $complete=$true
        return $destination
    } finally {
        if ($archive) { $archive.Dispose() }; $stream.Dispose()
        # This is only an incomplete archive just created by this function.
        if (!$complete -and [IO.File]::Exists($destination)) { [IO.File]::Delete($destination) }
    }
}
function Get-SafeHash($Path) {
    if (!(Test-Path -LiteralPath $Path -PathType Leaf)) { return $null }
    # .NET avoids autoloading an incompatible PowerShell 7 utility module
    # when a Windows PowerShell child inherits its parent's module search path.
    $stream=$null; $algorithm=[Security.Cryptography.SHA256]::Create()
    try {
        $stream=[IO.File]::Open($Path,[IO.FileMode]::Open,[IO.FileAccess]::Read,[IO.FileShare]::ReadWrite)
        return [BitConverter]::ToString($algorithm.ComputeHash($stream)).Replace('-','')
    } finally { if ($stream) { $stream.Dispose() }; $algorithm.Dispose() }
}
function Test-UnderRoot([string]$Path, [string]$Root) {
    if (!$Path -or !$Root) { return $false }
    try {
        $fullRoot = [IO.Path]::GetFullPath($Root).TrimEnd('\') + '\'
        return [IO.Path]::GetFullPath($Path).StartsWith($fullRoot, [StringComparison]::OrdinalIgnoreCase)
    } catch { return $false }
}
function Get-AppProcesses($Processes, [string]$InstallRoot) {
    $selected = @{}
    foreach ($item in $Processes) {
        $path = [string]$item.Path
        $known = $path -match '(?i)\\(?:shuzhi-automation-platform|SynapseAutomation)\\' -or $path -match '(?i)\\resources\\(?:synenv|services|supervisor|browsers)\\'
        if ((Test-UnderRoot $path $InstallRoot) -or $known) { $selected[$item.Id] = $item }
    }
    # Only app-owned browser descendants are exported, not unrelated Chrome tabs.
    for ($depth = 0; $depth -lt 12; $depth++) {
        $changed = $false
        foreach ($item in $Processes) {
            if (!$selected.ContainsKey($item.Id) -and $selected.ContainsKey($item.ParentId)) {
                $parent = $selected[$item.ParentId]
                if ($parent.StartedUtc -and $item.StartedUtc -and ([DateTime]$parent.StartedUtc) -gt ([DateTime]$item.StartedUtc)) { continue }
                $selected[$item.Id] = $item; $changed = $true
            }
        }
        if (!$changed) { break }
    }
    @($selected.Values)
}
function Get-ProcessRole($Process) {
    switch -Regex ([string]$Process.Name) {
        '(?i)supervisor' { return 'supervisor' }
        '(?i)redis' { return 'redis' }
        '(?i)chrome|chromium' { return 'browser' }
        '(?i)python|backend|worker' { return 'python_service' }
        default { return 'desktop' }
    }
}
function Get-LogEvent([string]$Line) {
    # Construct a new allowlisted event. Do NOT redact and export the original.
    $kind = $null
    if ($Line -match '(?i)backend health check failed') { $kind = 'backend_health_failed' }
    elseif ($Line -match '(?i)Restarting (?:persistently )?unhealthy service:\s*backend') { $kind = 'backend_health_restart' }
    elseif ($Line -match '(?i)Restarting exited service:\s*backend') { $kind = 'backend_exit_restart' }
    elseif ($Line -match '(?i)backend exited with code') { $kind = 'backend_exited' }
    elseif ($Line -match '(?i)backend started successfully') { $kind = 'backend_started' }
    elseif ($Line -match '(?i)Stopping backend') { $kind = 'backend_stopping' }
    elseif ($Line -match '(?i)Redis event read failed|Timeout reading from localhost:6379') { $kind = 'redis_read_failed' }
    elseif ($Line -match '(?i)\[AccountWarmup\].*(?:auto assist failed|unexpected browser event)') {
        if ($Line -match '(?i)page_crashed') { $kind = 'warmup_page_crashed' }
        elseif ($Line -match '(?i)browser_disconnected') { $kind = 'warmup_browser_disconnected' }
        elseif ($Line -match '(?i)page_closed|context_closed|Target page, context or browser has been closed') { $kind = 'warmup_target_closed' }
        elseif ($Line -match '(?i)timeout|timed out') { $kind = 'warmup_timeout' }
        else { $kind = 'warmup_error_unspecified' }
    }
    elseif ($Line -match '(?i)backend.*health recovered') { $kind = 'backend_health_recovered' }
    if (!$kind) { return $null }
    $sourceTime = $null
    if ($Line -match '(?<stamp>20\d{2}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[,.]\d{3})?)') { $sourceTime = $Matches.stamp }
    @{ observed_utc = Get-UtcStamp; source_time_as_logged = $sourceTime; event = $kind }
}
function Read-LogEvents($Directory, $Roots, $Offsets) {
    $files = @('supervisor\supervisor.log', 'supervisor\backend.log', 'fastapi_app.log', 'main.log')
    foreach ($root in $Roots) {
        foreach ($relative in $files) {
            $path = Join-Path $root $relative
            if (!(Test-Path -LiteralPath $path -PathType Leaf)) { continue }
            $stream = $null
            try {
                $stream = New-Object IO.FileStream($path, [IO.FileMode]::Open, [IO.FileAccess]::Read, ([IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete))
                $item = Get-Item -LiteralPath $path
                $identity = $item.CreationTimeUtc.Ticks
                $position = [long]0
                $skipPartial = $false
                $carry = ''
                if ($Offsets.ContainsKey($path) -and $Offsets[$path].identity -eq $identity -and $Offsets[$path].position -le $stream.Length) {
                    $position = $Offsets[$path].position; $carry = $Offsets[$path].carry
                } else { $position = [Math]::Max(0, $stream.Length - 131072); $skipPartial = $position -gt 0 }
                if ($stream.Length - $position -gt 262144) {
                    $position = $stream.Length - 262144; $skipPartial = $true; $carry = ''
                    Write-Record $Directory 'events.jsonl' @{ observed_utc=Get-UtcStamp; event='log_read_capped'; source=$relative }
                }
                [void]$stream.Seek($position, [IO.SeekOrigin]::Begin)
                # Snapshot length: a continuously growing source cannot keep
                # this read alive indefinitely or bypass the per-read cap.
                $length=[int][Math]::Min(262144,$stream.Length-$position)
                $buffer=New-Object byte[] $length; $read=0
                while ($read -lt $length) {
                    $count=$stream.Read($buffer,$read,$length-$read)
                    if ($count -le 0) { break }; $read+=$count
                }
                $text = $carry + [Text.Encoding]::UTF8.GetString($buffer,0,$read)
                $Offsets[$path] = @{position=$stream.Position; identity=$identity; carry=''}
                $lines = $text -split "`n"
                if ($text -and !$text.EndsWith("`n")) { $Offsets[$path].carry = $lines[-1]; $lines = @($lines | Select-Object -SkipLast 1) }
                if ($skipPartial) { $lines = @($lines | Select-Object -Skip 1) }
                foreach ($line in $lines) {
                    $event = Get-LogEvent $line
                    if ($event) { $event.source = $relative; Write-Record $Directory 'events.jsonl' $event }
                }
                if ($Offsets[$path].carry.Length -gt 32768) { $Offsets[$path].carry = '' }
            } catch {
                Write-Record $Directory 'events.jsonl' @{observed_utc=Get-UtcStamp; event='log_read_unavailable'; source=$relative; error_type=$_.Exception.GetType().Name}
            } finally { if ($stream) { $stream.Dispose() } }
        }
    }
}
function Start-LocalProbe([int]$Port, [string]$Kind, [int]$TimeoutMs = 1500) {
    if ($Port -lt 1 -or $Port -gt 65535) { throw 'Invalid local port' }
    $endpoint = '/health'
    if ($Kind -eq 'supervisor') { $endpoint = '/api/health' }
    # No proxy, redirects, credentials, cookies or arbitrary URLs.
    Add-Type -AssemblyName System.Net.Http
    $handler = New-Object Net.Http.HttpClientHandler
    $handler.UseProxy=$false; $handler.AllowAutoRedirect=$false; $handler.UseCookies=$false
    $client = New-Object Net.Http.HttpClient($handler)
    $client.Timeout=[TimeSpan]::FromMilliseconds($TimeoutMs)
    $client.MaxResponseContentBufferSize=8192
    @{client=$client; task=$client.GetAsync("http://127.0.0.1:$Port$endpoint"); timer=[Diagnostics.Stopwatch]::StartNew(); port=$Port; kind=$Kind; timeout_ms=$TimeoutMs}
}
function Complete-LocalProbe($Probe) {
    if (!$Probe.task.IsCompleted -and $Probe.timer.ElapsedMilliseconds -lt $Probe.timeout_ms) { return $null }
    $result = @{observed_utc=Get-UtcStamp; port=$Probe.port; expected=$Probe.kind; elapsed_ms=$Probe.timer.ElapsedMilliseconds; state='unknown'; service=$null; version=$null}
    $response = $null
    try {
        if (!$Probe.task.IsCompleted) { $Probe.client.CancelPendingRequests(); $result.state='timeout'; return $result }
        $response = $Probe.task.GetAwaiter().GetResult()
        $result.http_status = [int]$response.StatusCode
        if ([int]$response.StatusCode -ne 200) { $result.state='http_error'; return $result }
        # GetAsync buffers at most 8 KB under an overall timeout (also protects
        # against a local server slowly dripping an unfinished body).
        $body = $response.Content.ReadAsStringAsync().GetAwaiter().GetResult() | ConvertFrom-Json
        $fields=@{}
        foreach ($property in $body.PSObject.Properties) { $fields[$property.Name]=$property.Value }
        if ($Probe.kind -eq 'supervisor' -and $fields['status'] -eq 'ok' -and $fields['message'] -eq 'Supervisor is running') { $result.state='ok'; $result.service='supervisor' }
        elseif ($Probe.kind -ne 'supervisor' -and $fields['status'] -eq 'healthy' -and $fields['version']) {
            $result.state='ok'; $result.service='backend'
            if ([string]$fields['version'] -match '^\d{1,3}\.\d{1,3}\.\d{1,3}(?:[-+][a-zA-Z0-9.-]{1,32})?$') { $result.version=[string]$fields['version'] }
        }
        elseif ($Probe.kind -ne 'supervisor' -and $fields['status'] -eq 'ok' -and $fields['service'] -eq 'playwright-worker') { $result.state='ok'; $result.service='playwright-worker' }
        else { $result.state='identity_mismatch' }
    } catch {
        $errorObject = $_.Exception
        while ($errorObject.InnerException) { $errorObject=$errorObject.InnerException }
        if ($Probe.timer.ElapsedMilliseconds -ge $Probe.timeout_ms -or $errorObject -is [OperationCanceledException]) { $result.state='timeout' }
        elseif ($errorObject -is [Net.Sockets.SocketException]) { $result.state='connection_failed' }
        elseif ($errorObject -is [Net.WebException]) {
            $result.state = switch ($errorObject.Status.ToString()) {
                'Timeout' { 'timeout' }; 'ConnectFailure' { 'connection_failed' }; 'ProtocolError' { 'http_error' }; default { 'transport_error' }
            }
        } elseif ($errorObject -is [TimeoutException] -or $errorObject -is [IO.IOException]) { $result.state='read_failed_or_timeout' }
        else { $result.state='invalid_response' }
        $result.error_type=$errorObject.GetType().Name
    } finally { if ($response) { $response.Dispose() }; $Probe.client.Dispose() }
    return $result
}
function Get-WindowsCrashEvents($Directory, [DateTime]$Since, $Seen=@{}) {
    $reader = $null
    try {
        $stamp=$Since.ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ss.fffZ')
        $query = New-Object System.Diagnostics.Eventing.Reader.EventLogQuery('Application', [Diagnostics.Eventing.Reader.PathType]::LogName, "*[System[(EventID=1000 or EventID=1001 or EventID=1002) and TimeCreated[@SystemTime >= '$stamp']]]")
        $query.ReverseDirection=$true
        $reader=New-Object Diagnostics.Eventing.Reader.EventLogReader($query)
        $deadline=[Diagnostics.Stopwatch]::StartNew()
        for ($i=0; $i -lt 256; $i++) {
            if ($deadline.ElapsedMilliseconds -ge 2000) { break }
            $entry=$reader.ReadEvent([TimeSpan]::FromSeconds(1))
            if (!$entry) { break }
            try {
                $key=[string]$entry.RecordId
                if ($Seen.ContainsKey($key)) { continue }
                $Seen[$key]=$true
                $xml=[xml]$entry.ToXml(); $values=@{}
                foreach ($data in $xml.Event.EventData.Data) { if ($data.Name) { $values[[string]$data.Name]=[string]$data.'#text' } }
                $app = [string]$values['AppName']
                if (!$app) { $app=[string]$values['P1'] }
                if ($app -notmatch '(?i)^(?:python(?:w)?|chrome|chromium|supervisor|backend|playwright-worker|shuzhi[^\\/]*|synapse[^\\/]*|\u6570\u667a[^\\/]*)\.exe$') { continue }
                $module=[IO.Path]::GetFileName([string]$values['ModuleName'])
                if ($module -notmatch '^[a-zA-Z0-9_.-]{1,100}$') { $module=$null }
                $code=[string]$values['ExceptionCode']; if ($code -notmatch '^(?:0x)?[a-fA-F0-9]{8}$') { $code=$null }
                Write-Record $Directory 'events.jsonl' @{observed_utc=Get-UtcStamp; event='windows_application_event'; event_id=$entry.Id; time_utc=$entry.TimeCreated.ToUniversalTime().ToString('o'); application=([IO.Path]::GetFileName($app)); module=$module; exception_code=$code}
            } finally { $entry.Dispose() }
        }
    } catch { Write-Record $Directory 'events.jsonl' @{observed_utc=Get-UtcStamp; event='windows_events_unavailable'; error_type=$_.Exception.GetType().Name} }
    finally { if ($reader) { $reader.Dispose() } }
}
function Write-Summary($Directory, $Reason, $Stats) {
    $text = @"
Synapse warmup recorder - evidence summary
Stop reason: $Reason
Samples: $($Stats.samples)
Health failures: $($Stats.health_failures)
Process appearances/disappearances: $($Stats.process_changes)
Fault markers: $($Stats.markers)

Files: environment.json, samples.jsonl, probes.jsonl, events.jsonl, status.json.
All timestamps ending in Z are UTC. Source log times retain their original timezone.
CPU process percentages are normalized across all logical processors.
Disk percent is the aggregate Windows PDH counter, may exceed 100, and is not Task Manager active time.
Unavailable measurements are null, not zero. Samples can be delayed: inspect interval_ms.
An observed missing PID is not proof of a crash. Use supervisor/Windows events to corroborate.
Initial log tails may include older events: source_time_as_logged is not collection time.
No stack traces are captured; an alive but unresponsive API needs further profiling.
No automatic causal verdict is made from resource peaks or a single failed probe.
Raw logs, HTTP bodies, command lines, account data, cookies, proxy credentials,
environment variables, machine/user names and full paths are not exported.
Keep locally and review before manually sharing. Nothing is uploaded automatically.
"@
    [IO.File]::WriteAllText((Join-Path $Directory 'SUMMARY.txt'), $text, $script:Utf8)
}
