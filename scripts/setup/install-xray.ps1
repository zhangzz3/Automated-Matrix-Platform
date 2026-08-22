param(
    [string]$Version = "v26.3.27",
    [string]$Destination = "",
    [string]$ExpectedSha256 = "D004C39288CE9ADA487C6F398C7C545F7D749E44BDFDD59DBC9F865AFBA4E1AD"
)

$ErrorActionPreference = "Stop"

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "../..")).Path
if ([string]::IsNullOrWhiteSpace($Destination)) {
    $Destination = Join-Path $repoRoot "syn_backend\runtime\xray"
}

$asset = "Xray-windows-64.zip"
$url = "https://github.com/XTLS/Xray-core/releases/download/$Version/$asset"
$tempZip = Join-Path ([System.IO.Path]::GetTempPath()) ("xray-$Version-windows-64.zip")

Write-Host "Downloading Xray $Version..."
Invoke-WebRequest -Uri $url -OutFile $tempZip

$actualSha256 = (Get-FileHash -LiteralPath $tempZip -Algorithm SHA256).Hash
if ($actualSha256 -ne $ExpectedSha256) {
    throw "Xray ZIP SHA256 mismatch. Expected $ExpectedSha256, got $actualSha256"
}

New-Item -ItemType Directory -Force -Path $Destination | Out-Null
Expand-Archive -Path $tempZip -DestinationPath $Destination -Force

$binary = Join-Path $Destination "xray.exe"
if (-not (Test-Path $binary)) {
    throw "Xray extraction completed but xray.exe was not found: $binary"
}

& $binary version
Write-Host "Xray installed at $binary"
