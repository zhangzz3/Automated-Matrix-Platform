param(
    [Parameter(Mandatory = $true)]
    [string]$Path,

    [Parameter(Mandatory = $true)]
    [ValidateSet("version", "buildNumber")]
    [string]$Field
)

$versionInfo = Get-Content -Raw -LiteralPath $Path | ConvertFrom-Json
$value = $versionInfo.$Field

if ($null -eq $value -or [string]::IsNullOrWhiteSpace([string]$value)) {
    throw "Missing '$Field' in build version file: $Path"
}

Write-Output $value
