[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$PythonPath,
    [Parameter(Mandatory)][string]$CodeRoot,
    [Parameter(Mandatory)][string]$Config,
    [Parameter(Mandatory)][string]$ProjectRoot
)
$ErrorActionPreference = 'Stop'
$python = (Resolve-Path -LiteralPath $PythonPath).Path
$release = (Resolve-Path -LiteralPath $CodeRoot).Path
$settings = (Resolve-Path -LiteralPath $Config).Path
$dataRoot = (Resolve-Path -LiteralPath $ProjectRoot).Path
if (-not (Test-Path -LiteralPath $dataRoot -PathType Container)) { throw 'SQLITE_BACKUP_PROJECT_ROOT_INVALID' }
$env:PYTHONPATH = Join-Path $release 'src'
$env:ACTION_TRACKER_PROJECT_ROOT = $dataRoot
Push-Location -LiteralPath $release
try {
    & $python -m action_tracker backup --config $settings run
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
