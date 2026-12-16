[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$PythonPath,
    [Parameter(Mandatory)][string]$CodeRoot,
    [Parameter(Mandatory)][string]$Config,
    [Parameter(Mandatory)][string]$ProjectRoot,
    [Parameter(Mandatory)][string]$User,
    [ValidatePattern('^(?:[01]\d|2[0-3]):[0-5]\d$')][string]$LocalTime = '23:30',
    [switch]$Install
)
$ErrorActionPreference = 'Stop'
$name = 'ActionSKUTracker SQLite Backup V1'
$release = (Resolve-Path -LiteralPath $CodeRoot).Path
$python = (Resolve-Path -LiteralPath $PythonPath).Path
$settings = (Resolve-Path -LiteralPath $Config).Path
$dataRoot = (Resolve-Path -LiteralPath $ProjectRoot).Path
if (-not (Test-Path -LiteralPath $dataRoot -PathType Container)) { throw 'SQLITE_BACKUP_PROJECT_ROOT_INVALID' }
$runner = (Resolve-Path -LiteralPath (Join-Path $release 'scripts/run_sqlite_backup_job.ps1')).Path
$ps = (Get-Command 'powershell.exe' -CommandType Application | Select-Object -First 1).Source
$arguments = '-NoProfile -NonInteractive -File "{0}" -PythonPath "{1}" -CodeRoot "{2}" -Config "{3}" -ProjectRoot "{4}"' -f $runner, $python, $release, $settings, $dataRoot
if (-not $Install) {
    [pscustomobject]@{ Status = 'PREVIEW'; TaskName = $name; Program = $ps; Arguments = $arguments;
                      DailyLocalTime = $LocalTime; User = $User; StartWhenAvailable = $true;
                      RestartCount = 3; RestartIntervalMinutes = 15; MultipleInstances = 'IgnoreNew' } |
        ConvertTo-Json -Depth 3
    return
}

if (Get-ScheduledTask -TaskName $name -TaskPath '\' -ErrorAction SilentlyContinue) {
    throw 'SQLITE_BACKUP_TASK_ALREADY_EXISTS'
}
$at = [DateTime]::Today.Add([TimeSpan]::ParseExact($LocalTime, 'hh\:mm', [Globalization.CultureInfo]::InvariantCulture))
$action = New-ScheduledTaskAction -Execute $ps -Argument $arguments -WorkingDirectory $release
$trigger = New-ScheduledTaskTrigger -Daily -At $at
$settingsSet = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 15) -ExecutionTimeLimit (New-TimeSpan -Hours 2)
$principal = New-ScheduledTaskPrincipal -UserId $User -LogonType S4U -RunLevel Limited
Register-ScheduledTask -TaskName $name -TaskPath '\' -Action $action -Trigger $trigger `
    -Settings $settingsSet -Principal $principal -Description 'Verified single SQLite Archive Backup V1'
