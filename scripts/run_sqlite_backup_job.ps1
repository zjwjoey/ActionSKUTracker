[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$PythonPath,
    [Parameter(Mandatory)][string]$CodeRoot,
    [Parameter(Mandatory)][string]$Config
)
$ErrorActionPreference = 'Stop'
$python = (Resolve-Path -LiteralPath $PythonPath).Path
$release = (Resolve-Path -LiteralPath $CodeRoot).Path
$settings = (Resolve-Path -LiteralPath $Config).Path
$env:PYTHONPATH = Join-Path $release 'src'
Push-Location -LiteralPath $release
try {
    & $python -m action_tracker backup --config $settings run
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
