param([Parameter(Mandatory=$true)][string]$OptionsPath)
$ErrorActionPreference='Stop'
$options=Get-Content -LiteralPath $OptionsPath -Raw -Encoding UTF8 | ConvertFrom-Json
& (Join-Path $PSScriptRoot 'Collect.ps1') -SessionDirectory $options.session_directory -DurationMinutes $options.duration_minutes -BackendPort $options.backend_port -InstallRoot $options.install_root -DataRoot $options.data_root
