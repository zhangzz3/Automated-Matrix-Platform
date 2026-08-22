param(
    [string]$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
)

$ErrorActionPreference = "Stop"

function Remove-IfExists {
    param(
        [string]$Path,
        [switch]$RecreateDirectory
    )

    if (Test-Path -LiteralPath $Path) {
        try {
            Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction Stop
        } catch {
            Write-Warning "[prepare-release] Skip locked path: $Path ($($_.Exception.Message))"
        }
    }

    if ($RecreateDirectory) {
        New-Item -ItemType Directory -Path $Path -Force | Out-Null
    }
}

$resolvedRoot = (Resolve-Path -LiteralPath $ProjectRoot).Path
Write-Host "[prepare-release] Project root: $resolvedRoot"

$targetsToReset = @(
    @{ Path = (Join-Path $resolvedRoot "desktop-electron\dist-build"); Recreate = $false },
    @{ Path = (Join-Path $resolvedRoot "desktop-electron\dist-out"); Recreate = $false },
    @{ Path = (Join-Path $resolvedRoot "dist"); Recreate = $false },
    @{ Path = (Join-Path $resolvedRoot "dist-out"); Recreate = $false }
)

foreach ($target in $targetsToReset) {
    Remove-IfExists -Path $target.Path -RecreateDirectory:$target.Recreate
}

Write-Host "[prepare-release] Build outputs reset. Source and local runtime data were preserved."
