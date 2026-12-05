param(
    [string]$Date = "",
    [switch]$Resume,
    [switch]$DryRun,
    [string]$ProjectRoot = "",
    [string]$RunId = "",
    [switch]$NoNetwork
)

$ErrorActionPreference = "Stop"
$SourceRoot = Split-Path -Parent $PSScriptRoot
if (-not $PSBoundParameters.ContainsKey("ProjectRoot") -or [string]::IsNullOrWhiteSpace($ProjectRoot)) {
    $ProjectRoot = $SourceRoot
}
Set-Location $ProjectRoot
$env:ACTION_TRACKER_PROJECT_ROOT = $ProjectRoot
$env:PYTHONPATH = Join-Path $SourceRoot "src"

$arguments = @("-m", "action_tracker", "data-update")
if ($Date) { $arguments += @("--date", $Date) }
if ($Resume) { $arguments += "--resume" }
if ($DryRun) { $arguments += "--dry-run" }
if ($RunId) { $arguments += @("--run-id", $RunId) }
if ($NoNetwork) { $arguments += "--no-network" }

$activeFile = Join-Path $ProjectRoot 'runtime/deployment/active.json'
$active = if (Test-Path -LiteralPath $activeFile -PathType Leaf) {
    Get-Content -LiteralPath $activeFile -Raw -Encoding UTF8 | ConvertFrom-Json
}
if ($active -and $active.PSObject.Properties.Name -contains 'storage_v52_activation_sha256') {
    . (Join-Path $PSScriptRoot 'storage_v52_worker_manifest.ps1')
    $root = Resolve-V52WorkerPath $ProjectRoot
    $source = Resolve-V52WorkerPath $SourceRoot
    $release = Get-V52WorkerDeployment $root $source
    if ([Security.Principal.WindowsIdentity]::GetCurrent().User.Value -cne $release.Grant.writer_sid) {
        throw 'V52_DAILY_TASK_ACCOUNT_MISMATCH'
    }
    $launch = 'import sys; sys.path.insert(0, sys.argv.pop(1)); from action_tracker.cli import main; sys.exit(main(sys.argv[1:]))'
    $entryArgs = @('-I', '-B', '-X', 'utf8', '-c', $launch, (Join-Path $source 'src')) + $arguments[2..($arguments.Count - 1)]
    & $release.Python @entryArgs
}
else {
    & python @arguments
}
$exitCode = $LASTEXITCODE
exit $exitCode
