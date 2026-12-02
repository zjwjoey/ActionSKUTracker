[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)][ValidatePattern('^Action-V51-Candidate-[A-Za-z0-9_-]+$')][string]$TaskName,
    [switch]$Unregister
)
$ErrorActionPreference = 'Stop'
$task = Get-ScheduledTask -TaskName $TaskName -TaskPath '\' -ErrorAction SilentlyContinue
if (!$task) { Write-Output 'No matching candidate task.'; exit 0 }
$worker = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot 'run_storage_v51_worker.ps1')).Path
$ownedArgument = '-File "' + $worker + '"'
if ($task.Description -cne 'Action Storage V5.1 isolated candidate worker' -or
    @($task.Actions).Count -ne 1 -or !$task.Actions[0].Arguments.Contains($ownedArgument)) {
    throw 'The task is not an owned V5.1 candidate worker.'
}
if ($task.State -eq 'Running') { throw 'Wait for the active worker to finish before unregistering.' }
if ($Unregister -and $PSCmdlet.ShouldProcess($TaskName, 'Unregister isolated Action Storage V5.1 worker')) {
    Unregister-ScheduledTask -TaskName $TaskName -TaskPath '\' -Confirm:$false
}
