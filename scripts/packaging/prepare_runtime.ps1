param(
    [string]$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
)

$ErrorActionPreference = "Stop"

$root = (Resolve-Path -LiteralPath $ProjectRoot).Path
$hostPython = Join-Path $root "synenv\Scripts\python.exe"
$manifest = Join-Path $root "requirements-runtime.txt"
$runtimeRoot = Join-Path $root "dist\runtime\synenv"
$embeddedPython = Join-Path $runtimeRoot "_python"
$sitePackages = Join-Path $runtimeRoot "Lib\site-packages"

if (-not (Test-Path -LiteralPath $hostPython)) {
    throw "Packaging Python not found: $hostPython"
}
if (-not (Test-Path -LiteralPath $manifest)) {
    throw "Runtime requirements not found: $manifest"
}

$pythonBase = (& $hostPython -c "import sys; print(sys.base_prefix)").Trim()
if ($LASTEXITCODE -ne 0 -or -not $pythonBase -or -not (Test-Path -LiteralPath $pythonBase)) {
    throw "Failed to resolve the base Python runtime from $hostPython"
}

$expectedRuntimeParent = Join-Path $root "dist\runtime"
if (Test-Path -LiteralPath $runtimeRoot) {
    $resolvedRuntime = [System.IO.Path]::GetFullPath($runtimeRoot)
    $resolvedParent = [System.IO.Path]::GetFullPath($expectedRuntimeParent)
    if (-not $resolvedRuntime.StartsWith($resolvedParent, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing to clean runtime outside dist/runtime: $resolvedRuntime"
    }
    Remove-Item -LiteralPath $runtimeRoot -Recurse -Force
}

New-Item -ItemType Directory -Force -Path $embeddedPython, $sitePackages | Out-Null

$excludedDirs = @(
    (Join-Path $pythonBase "Lib\site-packages"),
    (Join-Path $pythonBase "Lib\test"),
    (Join-Path $pythonBase "Lib\idlelib"),
    (Join-Path $pythonBase "Lib\turtledemo"),
    (Join-Path $pythonBase "Lib\ensurepip"),
    (Join-Path $pythonBase "Scripts"),
    (Join-Path $pythonBase "Tools"),
    (Join-Path $pythonBase "Doc"),
    (Join-Path $pythonBase "include"),
    (Join-Path $pythonBase "libs"),
    "__pycache__"
)
$copyArgs = @(
    $pythonBase,
    $embeddedPython,
    "/E",
    "/NFL",
    "/NDL",
    "/NJH",
    "/NJS",
    "/XD"
) + $excludedDirs + @(
    "/XF",
    "*.pyc",
    "*.pyo",
    "*.pdb",
    "pythonw.exe"
)

& robocopy @copyArgs | Out-Null
if ($LASTEXITCODE -ge 8) {
    throw "Failed to stage embedded Python runtime (robocopy exit code $LASTEXITCODE)"
}

& $hostPython -m pip install --upgrade --target $sitePackages pip -r $manifest
if ($LASTEXITCODE -ne 0) {
    throw "Failed to install isolated runtime requirements"
}

$oldPythonPath = $env:PYTHONPATH
$oldNoUserSite = $env:PYTHONNOUSERSITE
try {
    $env:PYTHONPATH = $sitePackages
    $env:PYTHONNOUSERSITE = "1"
    & (Join-Path $embeddedPython "python.exe") -c "import fastapi, celery, patchright, redis, socksio; print('Runtime dependency probe passed')"
    if ($LASTEXITCODE -ne 0) {
        throw "Packaged runtime dependency probe failed"
    }
} finally {
    $env:PYTHONPATH = $oldPythonPath
    $env:PYTHONNOUSERSITE = $oldNoUserSite
}

Write-Host "Isolated packaged runtime ready: $runtimeRoot"
