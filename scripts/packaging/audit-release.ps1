param(
    [Parameter(Mandatory = $true)]
    [string]$PackageRoot,
    [string]$InstallerPath = "",
    [string]$ProjectRoot = "",
    [string]$ManifestPath = ""
)

$ErrorActionPreference = "Stop"

if ([string]::IsNullOrWhiteSpace($ProjectRoot)) {
    $ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
}
if ([string]::IsNullOrWhiteSpace($ManifestPath)) {
    $ManifestPath = Join-Path $PSScriptRoot "release-manifest.json"
}

# Keep this audit script ASCII-only so Windows PowerShell 5.1 parses it
# consistently when invoked by the batch packaging entry point.
$productNameExpected = -join ([char[]](0x6570, 0x667A, 0x81EA, 0x52A8, 0x5316, 0x5E73, 0x53F0))
$appDataProductMarker = '$APPDATA\' + $productNameExpected

function Resolve-ExistingPath {
    param([string]$Path, [string]$Label)
    if ([string]::IsNullOrWhiteSpace($Path) -or -not (Test-Path -LiteralPath $Path)) {
        throw "$Label not found: $Path"
    }
    return (Resolve-Path -LiteralPath $Path).Path
}

function Convert-ToReleasePath {
    param([string]$Path)
    return ($Path -replace "\\", "/").TrimStart("/")
}

function Test-PersistentUserDataPolicy {
    param([string]$ProjectRoot)

    $packageJsonPath = Resolve-ExistingPath `
        -Path (Join-Path $ProjectRoot "desktop-electron\package.json") `
        -Label "Electron package.json"
    $mainProcessPath = Resolve-ExistingPath `
        -Path (Join-Path $ProjectRoot "desktop-electron\src\main\index.js") `
        -Label "Electron main process"
    $installerScriptPath = Resolve-ExistingPath `
        -Path (Join-Path $ProjectRoot "desktop-electron\build\installer.nsh") `
        -Label "NSIS installer script"

    $packageJson = Get-Content -LiteralPath $packageJsonPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($packageJson.build.nsis.deleteAppDataOnUninstall -ne $false) {
        throw "Persistent-data policy failed: build.nsis.deleteAppDataOnUninstall must be false"
    }
    $appId = [string]$packageJson.build.appId
    if ($appId -ne "com.synapse.automation") {
        throw "Persistent-data policy failed: build.appId must remain com.synapse.automation"
    }
    $productName = [string]$packageJson.build.productName
    if ($productName -ne $productNameExpected) {
        throw "Persistent-data policy failed: build.productName must remain the expected product name"
    }

    $mainContent = Get-Content -LiteralPath $mainProcessPath -Raw -Encoding UTF8
    foreach ($marker in @(
        ("app.setName('" + $productNameExpected + "')"),
        "app.getPath('userData')",
        "path.join(userDataDir, 'data')",
        "env.SYNAPSE_DATA_DIR = dataDir",
        "env.CHROME_LOG_FILE = path.join(runtimeLogsDir, 'chromium.log')"
    )) {
        if ($mainContent.IndexOf($marker, [System.StringComparison]::Ordinal) -lt 0) {
            throw "Persistent-data policy failed: Electron main process missing marker '$marker'"
        }
    }

    $installerContent = Get-Content -LiteralPath $installerScriptPath -Raw -Encoding UTF8
    foreach ($marker in @(
        "customUnInit",
        '${isUpdated}',
        "deleteSynapseUserData",
        'StrCpy $deleteSynapseUserData "0"',
        'StrCpy $deleteSynapseUserData "1"',
        '!insertmacro KillSynapseProcess "supervisor.exe"',
        '!insertmacro KillSynapseProcess "redis-server.exe"',
        ('CreateShortCut "$DESKTOP\' + $productNameExpected + '.lnk" "$INSTDIR\' + $productNameExpected + '.exe"'),
        $appDataProductMarker,
        "MB_YESNO"
    )) {
        if ($installerContent.IndexOf($marker, [System.StringComparison]::Ordinal) -lt 0) {
            throw "Persistent-data policy failed: NSIS installer missing marker '$marker'"
        }
    }

    Write-Host "[audit-release] Persistent user data policy passed"
}

function Test-ReleaseTree {
    param([string]$Root, [string]$Label, [object]$Manifest)

    $resolvedRoot = Resolve-ExistingPath -Path $Root -Label $Label
    $violations = [System.Collections.Generic.List[string]]::new()
    $backendRoot = Join-Path $resolvedRoot "resources\syn_backend"
    $configRoot = Join-Path $resolvedRoot "resources\config"

    $forbiddenBackendRelativeDirectories = @(
        $Manifest.forbiddenBackendDirectories | ForEach-Object { Convert-ToReleasePath $_ }
    )
    $forbiddenConfigRelativeDirectories = @(
        $Manifest.forbiddenConfigDirectories | ForEach-Object { Convert-ToReleasePath $_ }
    )
    $forbiddenFileNames = @($Manifest.forbiddenFileNames)
    $forbiddenFileRegex = @($Manifest.forbiddenFileRegex)

    if (Test-Path -LiteralPath $backendRoot) {
        Get-ChildItem -LiteralPath $backendRoot -Recurse -Directory -Force -ErrorAction SilentlyContinue |
            Where-Object {
                $relativePath = Convert-ToReleasePath $_.FullName.Substring($backendRoot.Length)
                $forbiddenBackendRelativeDirectories -contains $relativePath
            } |
            ForEach-Object { $violations.Add($_.FullName) }

        Get-ChildItem -LiteralPath $backendRoot -Recurse -File -Force -ErrorAction SilentlyContinue |
            Where-Object {
                $name = $_.Name
                ($forbiddenFileNames -contains $name) -or
                @($forbiddenFileRegex | Where-Object { $name -match $_ }).Count -gt 0
            } |
            ForEach-Object { $violations.Add($_.FullName) }
    }

    if (Test-Path -LiteralPath $configRoot) {
        Get-ChildItem -LiteralPath $configRoot -Recurse -Directory -Force -ErrorAction SilentlyContinue |
            Where-Object {
                $relativePath = Convert-ToReleasePath $_.FullName.Substring($configRoot.Length)
                $forbiddenConfigRelativeDirectories -contains $relativePath
            } |
            ForEach-Object { $violations.Add($_.FullName) }

        Get-ChildItem -LiteralPath $configRoot -Recurse -File -Force -ErrorAction SilentlyContinue |
            Where-Object {
                $name = $_.Name
                ($forbiddenFileNames -contains $name) -or
                @($forbiddenFileRegex | Where-Object { $name -match $_ }).Count -gt 0
            } |
            ForEach-Object { $violations.Add($_.FullName) }
    }

    if ($violations.Count -gt 0) {
        Write-Host "[audit-release] $Label contains forbidden local data:" -ForegroundColor Red
        $violations | Sort-Object -Unique | ForEach-Object { Write-Host "  $_" -ForegroundColor Red }
        throw "$Label failed local-data audit"
    }

    $allFiles = @(Get-ChildItem -LiteralPath $resolvedRoot -Recurse -File -Force -ErrorAction Stop)
    $relativeFiles = @(
        $allFiles | ForEach-Object {
            Convert-ToReleasePath $_.FullName.Substring($resolvedRoot.Length)
        }
    )

    foreach ($group in $Manifest.requiredGroups) {
        foreach ($relativePath in @($group.files | Where-Object { -not [string]::IsNullOrWhiteSpace([string]$_) })) {
            $normalizedPath = Convert-ToReleasePath $relativePath
            $fullPath = Join-Path $resolvedRoot ($normalizedPath -replace "/", "\")
            if (-not (Test-Path -LiteralPath $fullPath -PathType Leaf)) {
                throw "$Label is missing required file [$($group.name)]: $normalizedPath"
            }
            if ((Get-Item -LiteralPath $fullPath).Length -le 0) {
                throw "$Label contains empty required file [$($group.name)]: $normalizedPath"
            }
        }

        foreach ($pattern in @($group.patterns | Where-Object { -not [string]::IsNullOrWhiteSpace([string]$_) })) {
            if (-not ($relativeFiles | Where-Object { $_ -match $pattern } | Select-Object -First 1)) {
                throw "$Label is missing required pattern [$($group.name)]: $pattern"
            }
        }
    }

    foreach ($contentRule in $Manifest.contentMarkers) {
        $normalizedPath = Convert-ToReleasePath $contentRule.file
        $fullPath = Join-Path $resolvedRoot ($normalizedPath -replace "/", "\")
        if (-not (Test-Path -LiteralPath $fullPath -PathType Leaf)) {
            throw "$Label is missing marker target: $normalizedPath"
        }
        $content = Get-Content -LiteralPath $fullPath -Raw -Encoding UTF8
        foreach ($marker in @($contentRule.markers | Where-Object { -not [string]::IsNullOrWhiteSpace([string]$_) })) {
            if ($content.IndexOf([string]$marker, [System.StringComparison]::OrdinalIgnoreCase) -lt 0) {
                throw "$Label has stale or incomplete code: $normalizedPath missing marker '$marker'"
            }
        }
    }

    Write-Host "[audit-release] $Label required groups passed: $(@($Manifest.requiredGroups).Count)"
    Write-Host "[audit-release] $Label passed: $resolvedRoot"
}

function Test-PackagedPythonRuntime {
    param([string]$Root, [string]$Label)

    $resolvedRoot = Resolve-ExistingPath -Path $Root -Label $Label
    $pythonPath = Join-Path $resolvedRoot "resources\synenv\_python\python.exe"
    $sitePackages = Join-Path $resolvedRoot "resources\synenv\Lib\site-packages"
    $pythonPath = Resolve-ExistingPath -Path $pythonPath -Label "$Label Python runtime"
    $sitePackages = Resolve-ExistingPath -Path $sitePackages -Label "$Label site-packages"

    $previousPythonPath = $env:PYTHONPATH
    try {
        $env:PYTHONPATH = $sitePackages
        & $pythonPath -c "import celery, fastapi, openai, patchright, playwright, redis, socks, socksio, uvicorn; print('packaged Python dependency probe passed')"
        if ($LASTEXITCODE -ne 0) {
            throw "$Label packaged Python dependency probe failed"
        }
        & $pythonPath -m pip check
        if ($LASTEXITCODE -ne 0) {
            throw "$Label packaged Python dependency consistency check failed"
        }
    } finally {
        $env:PYTHONPATH = $previousPythonPath
    }

    Write-Host "[audit-release] $Label packaged Python runtime passed"
}

$resolvedProjectRoot = Resolve-ExistingPath -Path $ProjectRoot -Label "Project root"
$resolvedManifestPath = Resolve-ExistingPath -Path $ManifestPath -Label "Release manifest"
$null = Test-PersistentUserDataPolicy -ProjectRoot $resolvedProjectRoot
$manifest = Get-Content -LiteralPath $resolvedManifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
if ([int]$manifest.schemaVersion -ne 1) {
    throw "Unsupported release manifest schema: $($manifest.schemaVersion)"
}
$resolvedPackageRoot = Resolve-ExistingPath -Path $PackageRoot -Label "Package root"
Test-ReleaseTree -Root $resolvedPackageRoot -Label "win-unpacked" -Manifest $manifest
Test-PackagedPythonRuntime -Root $resolvedPackageRoot -Label "win-unpacked"

if (-not [string]::IsNullOrWhiteSpace($InstallerPath)) {
    $resolvedInstaller = Resolve-ExistingPath -Path $InstallerPath -Label "Installer"
    $sevenZip = Join-Path $resolvedProjectRoot "desktop-electron\node_modules\7zip-bin\win\x64\7za.exe"
    $sevenZip = Resolve-ExistingPath -Path $sevenZip -Label "7-Zip"
    $tempRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("synapse-installer-audit-" + [guid]::NewGuid().ToString("N"))
    $outerRoot = Join-Path $tempRoot "outer"
    $appRoot = Join-Path $tempRoot "app"
    New-Item -ItemType Directory -Force -Path $outerRoot, $appRoot | Out-Null

    try {
        & $sevenZip x -y "-o$outerRoot" $resolvedInstaller | Out-Null
        if ($LASTEXITCODE -ne 0) {
            throw "Failed to extract installer for audit"
        }

        $payload = Get-ChildItem -LiteralPath $outerRoot -Recurse -File -Filter "app-*.7z" -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if ($payload) {
            & $sevenZip x -y "-o$appRoot" $payload.FullName | Out-Null
            if ($LASTEXITCODE -ne 0) {
                throw "Failed to extract installer application payload"
            }
        } else {
            $appRoot = $outerRoot
        }

        Test-ReleaseTree -Root $appRoot -Label "installer payload" -Manifest $manifest
        Test-PackagedPythonRuntime -Root $appRoot -Label "installer payload"
    } finally {
        if (Test-Path -LiteralPath $tempRoot) {
            Remove-Item -LiteralPath $tempRoot -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}

Write-Host "[audit-release] Release matches release-manifest.json and contains no detected local account, Cookie, proxy, database, log, profile, or material data."
