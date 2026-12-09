[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)][string]$SessionDirectory,
    [ValidateRange(1,60)][int]$DurationMinutes=30,
    [ValidateRange(2,30)][int]$IntervalSeconds=2,
    [ValidateRange(0,65535)][int]$BackendPort=0,
    [string]$InstallRoot='',
    [string]$DataRoot='',
    [ValidateRange(1,64)][int]$MaxMegabytes=32,
    [ValidateRange(0,3600)][int]$DurationSeconds=0
)
. (Join-Path $PSScriptRoot 'Core.ps1')
$session = [IO.Path]::GetFullPath($SessionDirectory)
if (!(Test-Path -LiteralPath (Join-Path $session 'session.token'))) { throw 'Session must be initialized by the recorder.' }
$started=[DateTime]::UtcNow
$watch=[Diagnostics.Stopwatch]::StartNew()
$limitSeconds=$DurationMinutes*60
if ($DurationSeconds -gt 0) { $limitSeconds=$DurationSeconds }
$stats=@{samples=0; health_failures=0; process_changes=0; markers=0}
$reason='duration_limit'; $pending=@{}; $previous=@{}; $offsets=@{}; $hashed=@{}; $seenWindowsEvents=@{}
$lastSample=-100.0; $lastProbe=-100.0; $lastLogs=-100.0; $lastPorts=-100.0; $lastEvents=-100.0
$listeners=@(); $processes=@(); $current=@(); $knownBackend=$BackendPort; $lastSampleClock=0.0
$warningCount=0; $totalBytes=0
$roots=New-Object 'System.Collections.Generic.List[string]'
if ($DataRoot) {
    $resolvedData=[IO.Path]::GetFullPath($DataRoot)
    $roots.Add((Join-Path $resolvedData 'logs'))
    # Accept either the data folder or its application parent.
    if (Test-Path -LiteralPath (Join-Path $resolvedData 'data\logs')) { $roots.Add((Join-Path $resolvedData 'data\logs')) }
}
foreach ($name in @(([string][char]0x6570 + [char]0x667a + [char]0x81ea + [char]0x52a8 + [char]0x5316 + [char]0x5e73 + [char]0x53f0), 'SynapseAutomation', 'shuzhi-automation-platform', 'synapse-automation')) {
    foreach ($base in @($env:APPDATA, $env:LOCALAPPDATA)) {
        if ($base) { $roots.Add((Join-Path $base "$name\data\logs")); $roots.Add((Join-Path $base "$name\logs")) }
    }
}
$roots=@($roots | Select-Object -Unique)

function Save-Status([string]$State) {
    # A concurrent UI read may briefly observe a partial file; it retries.
    Write-JsonFile (Join-Path $session 'status.json') @{state=$State; elapsed_seconds=[int]$watch.Elapsed.TotalSeconds; samples=$stats.samples; health_failures=$stats.health_failures; markers=$stats.markers; backend_port=$knownBackend; warnings=$warningCount; bytes=$totalBytes; stop_reason=$reason}
}
function Save-Identity([string]$Root, [string]$Tag) {
    if (!$Root -or $hashed.ContainsKey($Root)) { return }
    $hashed[$Root]=$true
    # Fixed small sources only. No recursive installation scanning or profiles.
    foreach ($relative in @('resources\app.asar','resources\supervisor\supervisor.exe','resources\syn_backend\fastapi_app\run.py','resources\syn_backend\fastapi_app\api\v1\account_warmup\router.py','resources\synenv\_python\python.exe')) {
        $file=Join-Path $Root $relative
        if (Test-Path -LiteralPath $file -PathType Leaf) {
            try {
                $info=Get-Item -LiteralPath $file
                if ($info.Length -le 128MB) { Write-Record $session 'events.jsonl' @{observed_utc=Get-UtcStamp; event='installation_file_identity'; root_tag=$Tag; component=$relative; bytes=$info.Length; sha256=Get-SafeHash $file} }
            } catch { }
        }
    }
}

try {
    Save-Status 'starting'
    Add-Type -Path (Join-Path $PSScriptRoot 'NativeMetrics.cs')
    $os=Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion'
    $drives=@(Get-PSDrive -PSProvider FileSystem | Where-Object { $_.Used -ne $null -and $_.Free -ne $null } | ForEach-Object {
        # Letter and free-space only, never volume labels or mount paths.
        if ($_.Name -match '^[A-Za-z]$') { @{drive=$_.Name; free_bytes=$_.Free; total_bytes=$_.Used+$_.Free} }
    })
    $native=[SynapseRecorder.NativeMetrics]::System()
    $chromeVersions=@()
    foreach ($base in @($env:ProgramFiles, ${env:ProgramFiles(x86)}, $env:LOCALAPPDATA)) {
        if (!$base) { continue }; $chrome=Join-Path $base 'Google\Chrome\Application\chrome.exe'
        if (Test-Path -LiteralPath $chrome -PathType Leaf) {
            $chromeVersions+=@{version=(Get-Item -LiteralPath $chrome).VersionInfo.FileVersion; sha256=Get-SafeHash $chrome}
        }
    }
    $warmupSizes=@()
    foreach ($root in $roots) {
        $file=Join-Path (Split-Path -Parent $root) 'db\account_warmup.json'
        if (Test-Path -LiteralPath $file -PathType Leaf) {
            $item=Get-Item -LiteralPath $file
            $warmupSizes+=@{bytes=$item.Length; modified_utc=$item.LastWriteTimeUtc.ToString('o')}
        }
    }
    Write-JsonFile (Join-Path $session 'environment.json') @{
        tool_version='1.0.0'; started_utc=$started.ToString('o'); timezone=[TimeZoneInfo]::Local.Id
        windows_product=$os.ProductName; windows_build=$os.CurrentBuildNumber
        powershell=$PSVersionTable.PSVersion.ToString(); logical_processors=[Environment]::ProcessorCount
        physical_memory_bytes=$native.TotalMemory; disks=$drives; chrome=$chromeVersions
        warmup_file_metadata=$warmupSizes; configured_backend_port=$BackendPort
        duration_seconds=$limitSeconds; sample_interval_seconds=$IntervalSeconds; max_bytes=$MaxMegabytes*1MB
        privacy='allowlisted measurements and reconstructed events; no raw logs or account content'
    }
    if ($InstallRoot) { Save-Identity ([IO.Path]::GetFullPath($InstallRoot)) 'selected' }
    Save-Status 'running'
    while ($watch.Elapsed.TotalSeconds -lt $limitSeconds) {
        if (Test-Path -LiteralPath (Join-Path $session 'stop.signal')) { $reason='user_stop'; break }
        if (Test-Path -LiteralPath (Join-Path $session 'mark.signal')) {
            Write-Record $session 'events.jsonl' @{observed_utc=Get-UtcStamp; event='user_fault_marker'}
            Remove-Item -LiteralPath (Join-Path $session 'mark.signal') -Force
            $stats.markers++
        }
        foreach ($key in @($pending.Keys)) {
            $result=Complete-LocalProbe $pending[$key]
            if ($result) {
                Write-Record $session 'probes.jsonl' $result
                if ($result.state -ne 'ok') { $stats.health_failures++ }
                if ($result.service -eq 'backend') { $knownBackend=[int]$result.port }
                $pending.Remove($key)
            }
        }
        $now=$watch.Elapsed.TotalSeconds
        if ($now-$lastSample -ge $IntervalSeconds) {
            $lastSample=$now
            try {
                $system=[SynapseRecorder.NativeMetrics]::System()
                $processes=@([SynapseRecorder.NativeMetrics]::Processes())
                $current=@(Get-AppProcesses $processes $InstallRoot)
                $present=@{}; $safeProcesses=@()
                foreach ($proc in $current) {
                    $identityKey="$($proc.Id):$($proc.StartedUtc)"; $present[$identityKey]=$proc
                    $cpu=$null; $readRate=$null; $writeRate=$null
                    if ($previous.ContainsKey($identityKey) -and $now -gt $lastSampleClock) {
                        $old=$previous[$identityKey]; $delta=$now-$lastSampleClock
                        if ($null -ne $proc.CpuSeconds -and $null -ne $old.CpuSeconds -and $proc.CpuSeconds -ge $old.CpuSeconds) { $cpu=[Math]::Round([Math]::Max(0,100*($proc.CpuSeconds-$old.CpuSeconds)/$delta/[Environment]::ProcessorCount),2) }
                        if ($null -ne $proc.ReadBytes -and $null -ne $old.ReadBytes -and $proc.ReadBytes -ge $old.ReadBytes) { $readRate=[Math]::Round(($proc.ReadBytes-$old.ReadBytes)/$delta) }
                        if ($null -ne $proc.WriteBytes -and $null -ne $old.WriteBytes -and $proc.WriteBytes -ge $old.WriteBytes) { $writeRate=[Math]::Round(($proc.WriteBytes-$old.WriteBytes)/$delta) }
                    } else { Write-Record $session 'events.jsonl' @{observed_utc=Get-UtcStamp; event='process_first_observed'; pid=$proc.Id; parent_pid=$proc.ParentId; role=Get-ProcessRole $proc; started_utc=$proc.StartedUtc}; $stats.process_changes++ }
                    $safeProcesses+=@{pid=$proc.Id; parent_pid=$proc.ParentId; role=Get-ProcessRole $proc; cpu_percent=$cpu; working_set=$proc.WorkingSet; private_bytes=$proc.PrivateBytes; read_bytes_per_second=$readRate; write_bytes_per_second=$writeRate}
                    if ($proc.Path) {
                        $match=[regex]::Match($proc.Path, '(?i)^(.*?)[\\]resources[\\]')
                        if ($match.Success) { Save-Identity $match.Groups[1].Value 'detected' }
                    }
                }
                foreach ($key in @($previous.Keys)) {
                    if (!$present.ContainsKey($key)) { Write-Record $session 'events.jsonl' @{observed_utc=Get-UtcStamp; event='process_no_longer_observed'; pid=$previous[$key].Id; role=Get-ProcessRole $previous[$key]}; $stats.process_changes++ }
                }
                Write-Record $session 'samples.jsonl' @{observed_utc=Get-UtcStamp; elapsed_seconds=[Math]::Round($now,2); interval_ms=[Math]::Round(1000*($now-$lastSampleClock)); system=$system; processes=$safeProcesses}
                $previous=$present; $lastSampleClock=$now; $stats.samples++
            } catch { $warningCount++; Write-Record $session 'events.jsonl' @{observed_utc=Get-UtcStamp; event='sample_unavailable'; error_type=$_.Exception.GetType().Name} }
            $totalBytes=[long]((Get-ChildItem -LiteralPath $session -File | Measure-Object -Property Length -Sum).Sum)
            if ($totalBytes -ge $MaxMegabytes*1MB) { $reason='size_limit'; break }
            Save-Status 'running'
        }
        if ($now-$lastPorts -ge 15) {
            $lastPorts=$now
            try { $listeners=@([SynapseRecorder.NativeMetrics]::Listeners()) } catch { $listeners=@(); $warningCount++ }
        }
        if ($now-$lastProbe -ge 5) {
            $lastProbe=$now
            # No /api/status polling: it performs extra server-side health checks.
            if (!$pending.ContainsKey('supervisor')) { $pending['supervisor']=Start-LocalProbe 7002 'supervisor' }
            $ports=@()
            if ($knownBackend -gt 0) { $ports+= $knownBackend }
            foreach ($listener in $listeners) {
                if ($listener.Port -ne 7002 -and $listener.Port -ne 6379 -and @($current | Where-Object { $_.Id -eq $listener.Id -and (Get-ProcessRole $_) -eq 'python_service' }).Count -gt 0) { $ports+=$listener.Port }
            }
            # At most four app-owned loopback listeners; no scanning random ports.
            foreach ($port in @($ports | Select-Object -Unique | Select-Object -First 4)) {
                $key="service:$port"
                if (!$pending.ContainsKey($key)) { $pending[$key]=Start-LocalProbe $port 'service' }
            }
        }
        if ($now-$lastLogs -ge 5) { $lastLogs=$now; Read-LogEvents $session $roots $offsets }
        if ($now-$lastEvents -ge 30) { $lastEvents=$now; Get-WindowsCrashEvents $session $started.AddMinutes(-1) $seenWindowsEvents }
        Start-Sleep -Milliseconds 100
    }
} catch {
    $reason='collector_error'; $warningCount++
    Write-Record $session 'events.jsonl' @{observed_utc=Get-UtcStamp; event='collector_error'; error_type=$_.Exception.GetType().Name; line=$_.InvocationInfo.ScriptLineNumber}
} finally {
    foreach ($probe in @($pending.Values)) { $probe.client.CancelPendingRequests(); $probe.client.Dispose() }
    if ('SynapseRecorder.NativeMetrics' -as [type]) { [SynapseRecorder.NativeMetrics]::Close() }
    try { Read-LogEvents $session $roots $offsets; Get-WindowsCrashEvents $session $started.AddMinutes(-1) $seenWindowsEvents } catch { }
    Write-Summary $session $reason $stats
    Save-Status 'finished'
    Write-JsonFile (Join-Path $session 'finished.json') @{finished_utc=Get-UtcStamp; reason=$reason; stats=$stats}
}
if ($reason -eq 'collector_error') { exit 1 }
