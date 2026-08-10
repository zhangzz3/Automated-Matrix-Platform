$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $PSScriptRoot
$backend = Join-Path $root "syn_backend"
$frontend = Join-Path $root "syn_frontend_react"
$desktop = Join-Path $root "desktop-electron"
$python = Join-Path $root "synenv\Scripts\python.exe"
$redis = Join-Path $backend "Redis\redis-server.exe"
$logs = Join-Path $root "logs\startup"
New-Item -ItemType Directory -Force -Path $logs | Out-Null

function Test-SynapseDataPayload([string]$DataDir) {
  $database = Join-Path $DataDir "db\database.db"

  if ((Test-Path $database) -and ((Get-Item $database).Length -gt 262144)) {
    return $true
  }
  return $false
}

function Resolve-AppDataSynapseDataDir {
  $candidates = @()
  if ($env:APPDATA -and (Test-Path $env:APPDATA)) {
    $candidates += Get-ChildItem $env:APPDATA -Directory -ErrorAction SilentlyContinue | ForEach-Object {
      $_.FullName
      Join-Path $_.FullName "data"
    }
  }

  $bestCandidate = $null
  $bestSize = 0
  foreach ($candidate in $candidates) {
    if (-not $candidate) {
      continue
    }
    $database = Join-Path $candidate "db\database.db"
    if ((Test-Path $database) -and ((Get-Item $database).Length -gt $bestSize)) {
      $bestCandidate = $candidate
      $bestSize = (Get-Item $database).Length
    }
  }

  if ($bestSize -gt 262144) {
    return $bestCandidate
  }
  return $null
}

function Copy-SynapseDataPayloadIfNeeded([string]$SourceDir, [string]$TargetDir) {
  if (-not (Test-Path $SourceDir)) {
    return
  }
  if (-not (Test-SynapseDataPayload $SourceDir)) {
    return
  }
  $sourceDatabase = Join-Path $SourceDir "db\database.db"
  $targetDatabase = Join-Path $TargetDir "db\database.db"
  $sourceSize = (Get-Item $sourceDatabase).Length
  $targetSize = 0
  if (Test-Path $targetDatabase) {
    $targetSize = (Get-Item $targetDatabase).Length
  }
  if ($targetSize -ge $sourceSize) {
    return
  }

  Write-Host "[INFO] Restoring local development data: $SourceDir -> $TargetDir"
  foreach ($name in @("db", "cookiesFile", "fingerprints", "browser_profiles", "videoFile", "uploads")) {
    $source = Join-Path $SourceDir $name
    if (-not (Test-Path $source)) {
      continue
    }
    $target = Join-Path $TargetDir $name
    New-Item -ItemType Directory -Force -Path $target | Out-Null
    Copy-Item -Path (Join-Path $source "*") -Destination $target -Recurse -Force -ErrorAction SilentlyContinue
  }
}

function Test-ListeningPort([int]$Port) {
  return [bool](Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
}

function Stop-SynapseRuntimeProcesses {
  $rootLower = $root.ToLowerInvariant()
  $keywords = @(
    "fastapi_app\run.py",
    "fastapi_app/run.py",
    "fastapi_app.main:app",
    "playwright_worker\worker.py",
    "playwright_worker/worker.py",
    "fastapi_app.tasks.celery_app",
    "synapse-worker"
  )

  $targets = Get-CimInstance Win32_Process | Where-Object {
    $cmd = ([string]$_.CommandLine).ToLowerInvariant()
    $exe = ([string]$_.ExecutablePath).ToLowerInvariant()
    $matched = $false
    foreach ($keyword in $keywords) {
      if ($cmd.Contains($keyword.ToLowerInvariant())) {
        $matched = $true
        break
      }
    }
    $matched -and ($cmd.Contains($rootLower) -or $exe.Contains($rootLower) -or $cmd.Contains("fastapi_app.main:app") -or $cmd.Contains("fastapi_app.tasks.celery_app") -or $cmd.Contains("playwright_worker"))
  } | Select-Object -ExpandProperty ProcessId -Unique

  foreach ($targetPid in $targets) {
    if ($targetPid -and $targetPid -ne $PID) {
      Write-Host "[INFO] Stopping stale Synapse runtime process PID $targetPid..."
      Stop-Process -Id $targetPid -Force -ErrorAction SilentlyContinue
    }
  }
}

function Stop-SynapsePortOwner([int]$Port) {
  $ownerPids = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
    Select-Object -ExpandProperty OwningProcess -Unique
  foreach ($ownerPid in $ownerPids) {
    if ($ownerPid -and $ownerPid -ne $PID) {
      Write-Host "[INFO] Stopping stale Synapse port $Port owner PID $ownerPid..."
      Stop-Process -Id $ownerPid -Force -ErrorAction SilentlyContinue
    }
  }
}

function Stop-SynapseElectron {
  $desktopLower = $desktop.ToLowerInvariant()
  $targets = Get-CimInstance Win32_Process | Where-Object {
    $cmd = ([string]$_.CommandLine).ToLowerInvariant()
    $exe = ([string]$_.ExecutablePath).ToLowerInvariant()
    $inDesktop = $cmd.Contains($desktopLower) -or $exe.Contains($desktopLower)
    $isDevElectron = $_.Name -eq "electron.exe"
    $isPackagedRuntime = $cmd.Contains("win-unpacked") -or $exe.Contains("win-unpacked")
    $inDesktop -and ($isDevElectron -or $isPackagedRuntime)
  } | Select-Object -ExpandProperty ProcessId -Unique

  foreach ($targetPid in $targets) {
    if ($targetPid -and $targetPid -ne $PID) {
      Write-Host "[INFO] Stopping stale Synapse Electron PID $targetPid..."
      Stop-Process -Id $targetPid -Force -ErrorAction SilentlyContinue
    }
  }
}

function Test-PlaywrightWorkerHealthy {
  try {
    $health = Invoke-RestMethod -Uri "http://127.0.0.1:7001/health" -Method Get -TimeoutSec 3
    return (
      [string]$health.status -eq "ok" -and
      [string]$health.service -eq "playwright-worker"
    )
  } catch {
    return $false
  }
}

function Stop-PlaywrightWorkerOnPort {
  $ownerPids = Get-NetTCPConnection -LocalPort 7001 -State Listen -ErrorAction SilentlyContinue |
    Select-Object -ExpandProperty OwningProcess -Unique
  foreach ($ownerPid in $ownerPids) {
    if ($ownerPid -and $ownerPid -ne $PID) {
      Stop-Process -Id $ownerPid -Force -ErrorAction SilentlyContinue
    }
  }
}

function Ensure-PlaywrightWorker {
  if (Test-PlaywrightWorkerHealthy) {
    Write-Host "[OK] Playwright Worker already healthy on port 7001."
    return
  }

  if (Test-ListeningPort 7001) {
    Write-Host "[WARN] Port 7001 is occupied by an unhealthy process. Restarting Playwright Worker..."
    Stop-PlaywrightWorkerOnPort
    Start-Sleep -Seconds 1
  } else {
    Write-Host "[INFO] Playwright Worker is not running. Starting it now..."
  }

  Start-Process `
    -FilePath $python `
    -ArgumentList @("playwright_worker\worker.py") `
    -WorkingDirectory $backend `
    -WindowStyle Hidden `
    -RedirectStandardOutput (Join-Path $logs "playwright_worker.out.log") `
    -RedirectStandardError (Join-Path $logs "playwright_worker.err.log")

  for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Seconds 1
    if (Test-PlaywrightWorkerHealthy) {
      Write-Host "[OK] Playwright Worker is healthy on port 7001."
      return
    }
  }

  throw "Playwright Worker failed to become healthy on port 7001."
}

$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
$env:SYNAPSE_APP_ROOT = $root
if (-not $env:SYNAPSE_DATA_DIR) {
  $env:SYNAPSE_DATA_DIR = $backend
}
$env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $root "browsers"
$env:PLAYWRIGHT_AUTO_INSTALL = "0"
$env:PLAYWRIGHT_HEADLESS = "true"
$env:PLAYWRIGHT_WORKER_PORT = "7001"
$env:BACKEND_PORT = "7000"
$env:SYN_BACKEND_PORT = "7000"
$env:SYN_BACKEND_URL = "http://127.0.0.1:7000"
$env:NEXT_PUBLIC_API_BASE_URL = "http://127.0.0.1:7000"
$env:PYTHONPATH = "$backend;$env:PYTHONPATH"

Stop-SynapseRuntimeProcesses
Stop-SynapseElectron
Stop-SynapsePortOwner 3000
Stop-SynapsePortOwner 7000
Stop-SynapsePortOwner 7001
Start-Sleep -Seconds 1

$legacyDataDir = Resolve-AppDataSynapseDataDir
if ($legacyDataDir) {
  Copy-SynapseDataPayloadIfNeeded $legacyDataDir $env:SYNAPSE_DATA_DIR
}

if (-not (Test-ListeningPort 6379)) {
  Start-Process -FilePath $redis -ArgumentList @("--port", "6379") -WorkingDirectory $backend -WindowStyle Hidden -RedirectStandardOutput (Join-Path $logs "redis.out.log") -RedirectStandardError (Join-Path $logs "redis.err.log")
}

Start-Sleep -Seconds 1

if (-not (Test-ListeningPort 7000)) {
  $env:PORT = "7000"
  Start-Process -FilePath $python -ArgumentList @("-m", "uvicorn", "fastapi_app.main:app", "--host", "0.0.0.0", "--port", "7000", "--log-level", "info") -WorkingDirectory $backend -WindowStyle Hidden -RedirectStandardOutput (Join-Path $logs "backend.out.log") -RedirectStandardError (Join-Path $logs "backend.err.log")
}

Ensure-PlaywrightWorker

$celeryRunning = Get-CimInstance Win32_Process | Where-Object {
  $_.Name -eq "python.exe" -and
  $_.CommandLine -like "*celery*"
}
if (-not $celeryRunning) {
  Start-Process -FilePath $python -ArgumentList @("-m", "celery", "-A", "fastapi_app.tasks.celery_app", "worker", "--loglevel=info", "--pool=threads", "--concurrency=100") -WorkingDirectory $backend -WindowStyle Hidden -RedirectStandardOutput (Join-Path $logs "celery.out.log") -RedirectStandardError (Join-Path $logs "celery.err.log")
}

if (-not (Test-ListeningPort 3000)) {
  $env:PORT = "3000"
  Start-Process -FilePath "npm.cmd" -ArgumentList @("run", "dev") -WorkingDirectory $frontend -WindowStyle Hidden -RedirectStandardOutput (Join-Path $logs "frontend.out.log") -RedirectStandardError (Join-Path $logs "frontend.err.log")
}

for ($i = 0; $i -lt 45; $i++) {
  if ((Test-ListeningPort 3000) -and (Test-ListeningPort 7000)) {
    break
  }
  Start-Sleep -Seconds 1
}

$env:SYNAPSE_USE_EXTERNAL_STACK = "1"
$env:SYNAPSE_START_SERVICES = "0"
$env:SYNAPSE_START_FRONTEND = "0"
$env:NEXT_PUBLIC_SYN_BACKEND_URL = "http://127.0.0.1:7000"
$env:NEXT_PUBLIC_BACKEND_URL = "http://127.0.0.1:7000"

Start-Process -FilePath "npm.cmd" -ArgumentList @("run", "start") -WorkingDirectory $desktop -WindowStyle Hidden -RedirectStandardOutput (Join-Path $logs "desktop-electron.out.log") -RedirectStandardError (Join-Path $logs "desktop-electron.err.log")
