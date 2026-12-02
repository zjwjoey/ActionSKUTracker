[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Python,
    [Parameter(Mandatory)][string]$Scope,
    [Parameter(Mandatory)][string]$Workspace,
    [Parameter(Mandatory)][string]$Profile,
    [switch]$ValidateOnly
)
$ErrorActionPreference = 'Stop'
$env:PYTHONPATH = Join-Path (Split-Path -Parent $PSScriptRoot) 'src'
$env:PYTHONDONTWRITEBYTECODE = '1'
$arguments = @('-m', 'action_tracker', 'storage-v5', '--scope', $Scope,
    'worker-run', '--workspace', $Workspace, '--profile', $Profile)
if ($ValidateOnly) { $arguments += '--validate-only' }
& $Python @arguments
exit $LASTEXITCODE
