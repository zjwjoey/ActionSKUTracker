function Resolve-V52WorkerPath([string]$Path) {
    if ($Path -notmatch '^[A-Za-z]:[\\/]' -or $Path -match '["%\x00-\x1f]') {
        throw 'V52_WORKER_LOCAL_PATH_REQUIRED'
    }
    (Resolve-Path -LiteralPath $Path -ErrorAction Stop).Path
}

function Get-V52WorkerFileHash([string]$Path) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $stream = [IO.File]::OpenRead($Path)
        try { ([BitConverter]::ToString($sha.ComputeHash($stream))).Replace('-', '').ToLowerInvariant() }
        finally { $stream.Dispose() }
    }
    finally { $sha.Dispose() }
}

function Get-V52WorkerDeployment([string]$DataRoot, [string]$SourceRoot, [switch]$RequireReady) {
    $deploymentDir = Join-Path $DataRoot 'runtime/deployment'
    $active = Get-Content -LiteralPath (Join-Path $deploymentDir 'active.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    $grant = Get-Content -LiteralPath (Join-Path $deploymentDir 'storage-v52-activation.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    if ((Resolve-V52WorkerPath $active.data_root) -ne $DataRoot -or
        (Resolve-V52WorkerPath $active.source_checkout) -ne $SourceRoot -or
        $active.storage_v52_activation_sha256 -notmatch '^[a-f0-9]{64}$' -or
        $active.storage_v52_activation_sha256 -cne $grant.document_sha256 -or
        $active.code_sha -notmatch '^[a-f0-9]{40}$' -or
        $active.code_sha -cne $grant.target_release_sha -or
        $grant.writer_sid -notmatch '^S-1-(?:[0-9]+-)+[0-9]+$') {
        throw 'V52_WORKER_DEPLOYMENT_BINDING_MISMATCH'
    }
    $python = Resolve-V52WorkerPath $grant.worker_python
    if ($grant.worker_python_sha256 -notmatch '^[a-f0-9]{64}$' -or
        (Get-V52WorkerFileHash $python) -cne $grant.worker_python_sha256) {
        throw 'V52_WORKER_PYTHON_IDENTITY_MISMATCH'
    }
    $env:GIT_OPTIONAL_LOCKS = '0'
    $actualHead = (& git -C $SourceRoot rev-parse HEAD).Trim()
    if ($LASTEXITCODE -ne 0 -or $actualHead -cne $grant.target_release_sha) {
        throw 'V52_WORKER_RELEASE_MISMATCH'
    }
    $dirty = & git -C $SourceRoot status --porcelain
    if ($LASTEXITCODE -ne 0 -or $dirty) { throw 'V52_WORKER_RELEASE_DIRTY' }
    # This administrative read checks the canonical grant without opening
    # PRIMARY or decrypting the worker's Kopia credential.
    $src = Join-Path $SourceRoot 'src'
    $check = 'import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); from action_tracker.operations.storage_v52_activation import read_pinned_grant; paths, grant = read_pinned_grant(Path(sys.argv[2]))'
    if ($RequireReady) {
        $check += '; from action_tracker.operations.storage_v52_bootstrap_archive import read_verified_bootstrap; read_verified_bootstrap(paths, grant)'
    }
    & $python -I -B -X utf8 -c $check $src $DataRoot
    if ($LASTEXITCODE -ne 0) { throw 'V52_WORKER_PINNED_GRANT_INVALID' }
    [pscustomobject]@{Python=$python; Grant=$grant; Source=$SourceRoot; Data=$DataRoot}
}

function New-V52WorkerTaskDefinition($Shell, $Argument, $DataRoot, $User, $Description) {
    $action = New-ScheduledTaskAction -Execute $Shell -Argument $Argument -WorkingDirectory $DataRoot
    $trigger = New-ScheduledTaskTrigger -AtStartup
    $settingsArgs = @{Disable=$true; MultipleInstances='IgnoreNew'; StartWhenAvailable=$true;
        ExecutionTimeLimit=[TimeSpan]::Zero; RestartCount=3; RestartInterval=(New-TimeSpan -Minutes 2)}
    $settings = New-ScheduledTaskSettingsSet @settingsArgs
    $principal = New-ScheduledTaskPrincipal -UserId $User -LogonType Password -RunLevel Limited
    $definitionArgs = @{Action=$action; Trigger=$trigger; Settings=$settings; Principal=$principal;
        Description=$Description}
    New-ScheduledTask @definitionArgs
}
