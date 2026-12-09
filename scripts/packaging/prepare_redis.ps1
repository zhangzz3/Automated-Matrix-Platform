param(
    [string]$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path,
    [string]$SourcePath = ""
)

$ErrorActionPreference = "Stop"

$root = (Resolve-Path -LiteralPath $ProjectRoot).Path
$destination = Join-Path $root "desktop-electron\resources\redis"
$serverDestination = Join-Path $destination "redis-server.exe"

New-Item -ItemType Directory -Force -Path $destination | Out-Null

$candidates = [System.Collections.Generic.List[string]]::new()
if ($SourcePath) { $candidates.Add($SourcePath) }
if ($env:SYNAPSE_REDIS_PATH) { $candidates.Add($env:SYNAPSE_REDIS_PATH) }
$candidates.Add((Join-Path $root "syn_backend\Redis"))

$redisCommand = Get-Command redis-server.exe -ErrorAction SilentlyContinue
if ($redisCommand) { $candidates.Add($redisCommand.Source) }

foreach ($programRoot in @(${env:ProgramFiles}, ${env:ProgramFiles(x86)})) {
    if ($programRoot) { $candidates.Add((Join-Path $programRoot "Redis")) }
}

$sourceDirectory = $null
foreach ($candidate in $candidates) {
    if (-not $candidate) { continue }
    $candidatePath = $candidate
    if (Test-Path -LiteralPath $candidatePath -PathType Leaf) {
        $candidatePath = Split-Path -Parent $candidatePath
    }
    if (Test-Path -LiteralPath (Join-Path $candidatePath "redis-server.exe")) {
        $sourceDirectory = (Resolve-Path -LiteralPath $candidatePath).Path
        break
    }
}

if (-not $sourceDirectory) {
    if (Test-Path -LiteralPath $serverDestination) {
        Write-Host "Local Redis runtime already staged: $destination"
        exit 0
    }
    throw "redis-server.exe was not found. Install Redis or set SYNAPSE_REDIS_PATH."
}

$requiredFiles = @("redis-server.exe")
$optionalFiles = @("redis-cli.exe", "EventLog.dll")

foreach ($name in $requiredFiles) {
    $source = Join-Path $sourceDirectory $name
    if (-not (Test-Path -LiteralPath $source)) {
        throw "Required Redis runtime file not found: $source"
    }
    Copy-Item -LiteralPath $source -Destination $destination -Force
}

$redisConfig = Join-Path $sourceDirectory "redis.windows.conf"
if (-not (Test-Path -LiteralPath $redisConfig)) {
    $redisConfig = Join-Path $sourceDirectory "redis.conf"
}
if (-not (Test-Path -LiteralPath $redisConfig)) {
    throw "Required Redis runtime config not found: $sourceDirectory\redis.windows.conf or $sourceDirectory\redis.conf"
}
Copy-Item -LiteralPath $redisConfig -Destination (Join-Path $destination "redis.windows.conf") -Force

foreach ($name in $optionalFiles) {
    $source = Join-Path $sourceDirectory $name
    if (Test-Path -LiteralPath $source) {
        Copy-Item -LiteralPath $source -Destination $destination -Force
    }
}

$sizeBytes = (Get-ChildItem -LiteralPath $destination -File | Measure-Object Length -Sum).Sum
Write-Host ("Local Redis runtime ready: {0} ({1:N2} MB)" -f $destination, ($sizeBytes / 1MB))
