[CmdletBinding(SupportsShouldProcess)]
param([switch]$Uninstall)
$ErrorActionPreference = 'Stop'
$name = 'ActionSKUTracker SQLite Backup V1'
$task = Get-ScheduledTask -TaskName $name -TaskPath '\' -ErrorAction SilentlyContinue
if (-not $task) {
    [pscustomobject]@{ Status = 'NOT_INSTALLED'; TaskName = $name } | ConvertTo-Json
    return
}
if ($task.Description -ne 'Verified single SQLite Archive Backup V1' -or
        $task.Actions.Count -ne 1 -or $task.Actions[0].Arguments -notmatch 'run_sqlite_backup_job\.ps1') {
    throw 'SQLITE_BACKUP_TASK_OWNERSHIP_UNVERIFIED'
}
if (-not $Uninstall) {
    [pscustomobject]@{ Status = 'PREVIEW'; TaskName = $name; State = $task.State.ToString() } | ConvertTo-Json
    return
}
if ($task.State -eq 'Running') {
    throw 'SQLITE_BACKUP_TASK_RUNNING'
}
if ($PSCmdlet.ShouldProcess($name, 'Unregister scheduled task')) {
    Unregister-ScheduledTask -TaskName $name -TaskPath '\' -Confirm:$false
}
