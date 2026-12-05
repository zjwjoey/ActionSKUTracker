[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$DataRoot,
    [ValidateRange(1,3600)][int]$PollSeconds = 30,
    [switch]$ValidateOnly
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'storage_v52_worker_manifest.ps1')
$root = Resolve-V52WorkerPath $DataRoot
$source = Resolve-V52WorkerPath (Split-Path -Parent $PSScriptRoot)
$deployment = Get-V52WorkerDeployment $root $source
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
if ($identity.User.Value -cne $deployment.Grant.writer_sid) {
    throw 'V52_WORKER_TASK_ACCOUNT_MISMATCH'
}
$src = Join-Path $source 'src'
$launch = 'import sys; sys.path.insert(0, sys.argv.pop(1)); from action_tracker.cli import main; sys.exit(main(sys.argv[1:]))'
$entryArgs = @('-I', '-B', '-X', 'utf8', '-c', $launch, $src, 'storage-v52-worker',
    '--data-root', $root, '--poll-seconds', [string]$PollSeconds)
if ($ValidateOnly) { $entryArgs += '--validate-only' }
& $deployment.Python @entryArgs
exit $LASTEXITCODE
