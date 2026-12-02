[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)][ValidatePattern('^Action-V51-Candidate-[A-Za-z0-9_-]+$')][string]$TaskName,
    [Parameter(Mandatory)][string]$Python,
    [Parameter(Mandatory)][string]$Scope,
    [Parameter(Mandatory)][string]$Workspace,
    [Parameter(Mandatory)][string]$Profile,
    [ValidateRange(1, 60)][int]$IntervalMinutes = 5,
    [switch]$Register
)
$ErrorActionPreference = 'Stop'
$worker = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot 'run_storage_v51_worker.ps1')).Path
$Python = (Resolve-Path -LiteralPath $Python).Path
$Scope = (Resolve-Path -LiteralPath $Scope).Path
$Workspace = (Resolve-Path -LiteralPath $Workspace).Path
$Profile = (Resolve-Path -LiteralPath $Profile).Path
$shell = (Get-Process -Id $PID).Path
& $shell -NoProfile -NonInteractive -File $worker -Python $Python -Scope $Scope -Workspace $Workspace -Profile $Profile -ValidateOnly
if ($LASTEXITCODE -ne 0) { throw 'The isolated worker profile did not validate.' }
if (!$Register) {
    Write-Output "Validated candidate task $TaskName. Registration requires -Register."
    exit 0
}
if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) { throw 'The task name already exists.' }
$argument = "-NoProfile -NonInteractive -WindowStyle Hidden -File `"$worker`" -Python `"$Python`" -Scope `"$Scope`" -Workspace `"$Workspace`" -Profile `"$Profile`""
$action = New-ScheduledTaskAction -Execute $shell -Argument $argument -WorkingDirectory $Scope
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes)
$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 8)
if ($PSCmdlet.ShouldProcess($TaskName, 'Register isolated Action Storage V5.1 worker')) {
    Register-ScheduledTask -TaskName $TaskName -Description 'Action Storage V5.1 isolated candidate worker' `
        -Action $action -Trigger $trigger -Principal $principal -Settings $settings
}
