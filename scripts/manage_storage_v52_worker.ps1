[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)][string]$DataRoot,
    [ValidateSet('Preview','Register','Enable','Disable','Remove')][string]$Mode = 'Preview',
    [ValidateRange(1,3600)][int]$PollSeconds = 30,
    [PSCredential]$Credential
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'storage_v52_worker_manifest.ps1')
$root = Resolve-V52WorkerPath $DataRoot
$source = Resolve-V52WorkerPath (Split-Path -Parent $PSScriptRoot)
$launcher = Resolve-V52WorkerPath (Join-Path $PSScriptRoot 'run_storage_v52_worker.ps1')
$taskName = 'Action-V52-Production-Archive'
$taskPath = '\'
$description = "Action V5.2 production archive worker | $root"
$shell = Resolve-V52WorkerPath (Join-Path $env:SystemRoot 'System32/WindowsPowerShell/v1.0/powershell.exe')
$actionPrefix = '-NoProfile -NonInteractive -WindowStyle Hidden -File "' + $launcher + '" -DataRoot "' + $root + '"'
$argument = "$actionPrefix -PollSeconds $PollSeconds"

if ($Mode -in @('Preview','Register','Enable')) {
    $deployment = Get-V52WorkerDeployment $root $source -RequireReady:($Mode -eq 'Enable')
}
$task = Get-ScheduledTask -TaskName $taskName -TaskPath $taskPath -ErrorAction SilentlyContinue
if ($task -and ($task.Description -cne $description -or @($task.Actions).Count -ne 1 -or
        $task.Actions[0].Execute -ne $shell -or
        $task.Actions[0].Arguments -cnotmatch ('^' + [regex]::Escape($actionPrefix) + ' -PollSeconds [0-9]{1,4}$'))) {
    throw 'V52_WORKER_EXISTING_TASK_OWNERSHIP_MISMATCH'
}
if ($Mode -eq 'Preview') {
    [pscustomobject]@{Task=$taskName; Mode=$Mode; SID=$deployment.Grant.writer_sid; DataRoot=$root;
        Trigger='AtStartup'; RunLevel='Limited'; LogonType='Password'; MultipleInstances='IgnoreNew';
        RestartCount=3; RestartIntervalMinutes=2; ExecutionTimeLimit='PT0S';
        PollSeconds=$PollSeconds; InitiallyDisabled=$true; ExistingState=[string]$task.State} |
        ConvertTo-Json -Compress
    return
}

if ($Mode -eq 'Register') {
    if ($task) { throw 'V52_WORKER_TASK_ALREADY_EXISTS' }
    if (!$Credential) { throw 'V52_WORKER_TASK_CREDENTIAL_REQUIRED' }
    $account = [Security.Principal.NTAccount]::new($Credential.UserName)
    $sid = $account.Translate([Security.Principal.SecurityIdentifier]).Value
    if ($sid -cne $deployment.Grant.writer_sid) { throw 'V52_WORKER_TASK_ACCOUNT_MISMATCH' }
    if ($PSCmdlet.ShouldProcess($taskName, 'Register disabled production archive worker')) {
        $definition = New-V52WorkerTaskDefinition $shell $argument $root $Credential.UserName $description
        $registerArgs = @{TaskName=$taskName; TaskPath=$taskPath; InputObject=$definition;
            User=$Credential.UserName; Password=$Credential.GetNetworkCredential().Password}
        try { Register-ScheduledTask @registerArgs | Out-Null }
        finally { $registerArgs.Remove('Password') }
    }
    return
}
if (!$task) { throw 'V52_WORKER_TASK_NOT_FOUND' }

if ($Mode -eq 'Enable') {
    $user = $task.Principal.UserId
    $sid = if ($user -match '^S-1-(?:[0-9]+-)+[0-9]+$') { $user }
        else { [Security.Principal.NTAccount]::new($user).Translate([Security.Principal.SecurityIdentifier]).Value }
    if ($sid -cne $deployment.Grant.writer_sid -or $task.Principal.RunLevel -ne 'Limited' -or
        $task.Principal.LogonType -ne 'Password') {
        throw 'V52_WORKER_TASK_ACCOUNT_MISMATCH'
    }
    if ($PSCmdlet.ShouldProcess($taskName, 'Enable production archive worker')) {
        Enable-ScheduledTask -TaskName $taskName -TaskPath $taskPath
    }
    return
}

if ($Mode -eq 'Disable' -and $PSCmdlet.ShouldProcess($taskName, 'Disable and drain production archive worker')) {
    Disable-ScheduledTask -TaskName $taskName -TaskPath $taskPath | Out-Null
    $state = Resolve-V52WorkerPath (Join-Path $root 'runtime/db/v52-recovery')
    $healthPath = Join-Path $state 'archive-service.json'
    $drain = 'CHECK_PENDING'
    if (Test-Path -LiteralPath $healthPath -PathType Leaf) {
        $health = Get-Content -LiteralPath $healthPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($health.instance -match '^[a-f0-9]{32}$' -and $health.phase -in @('STARTING','POLLING')) {
            $target = Join-Path $state 'archive-service-stop.json'
            $stage = Join-Path $state ('.stop-' + [guid]::NewGuid().ToString('N') + '.json')
            $request = @{contract='STORAGE_V52_ARCHIVE_SERVICE_V1'; stop_instance=$health.instance} | ConvertTo-Json -Compress
            [IO.File]::WriteAllText($stage, $request, [Text.UTF8Encoding]::new($false))
            if ([IO.File]::Exists($target)) {
                [IO.File]::Replace($stage, $target, [Management.Automation.Language.NullString]::Value)
            }
            else { [IO.File]::Move($stage, $target) }
            $drain = 'REQUESTED'
        }
    }
    [pscustomobject]@{Task=$taskName; Mode=$Mode; Drain=$drain} | ConvertTo-Json -Compress
    return
}

if ($Mode -eq 'Remove') {
    if ($task.State -ne 'Disabled') { throw 'V52_WORKER_DISABLE_AND_DRAIN_REQUIRED' }
    $scheduler = New-Object -ComObject 'Schedule.Service'
    $scheduler.Connect()
    if ($scheduler.GetFolder($taskPath).GetTask($taskName).GetInstances(0).Count -ne 0) {
        throw 'V52_WORKER_DRAIN_IN_PROGRESS'
    }
    if ($PSCmdlet.ShouldProcess($taskName, 'Unregister the disabled production archive worker')) {
        Unregister-ScheduledTask -TaskName $taskName -TaskPath $taskPath -Confirm:$false
    }
}
