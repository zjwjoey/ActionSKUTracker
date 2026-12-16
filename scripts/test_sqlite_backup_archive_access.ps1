[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Primary,
    [Parameter(Mandatory)][string]$ArchiveRoot,
    [switch]$Probe
)

$ErrorActionPreference = 'Stop'
$source = (Resolve-Path -LiteralPath $Primary).ProviderPath
$archive = (Resolve-Path -LiteralPath $ArchiveRoot).ProviderPath
if (-not (Test-Path -LiteralPath $source -PathType Leaf) -or
    -not (Test-Path -LiteralPath $archive -PathType Container)) {
    throw 'SQLITE_BACKUP_PROBE_PATH_INVALID'
}

function Assert-DirectVolumePath([string]$Path) {
    $item = Get-Item -LiteralPath $Path -Force
    while ($null -ne $item) {
        if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw 'SQLITE_BACKUP_PROBE_REPARSE_POINT_REQUIRES_VERIFICATION'
        }
        $parent = if ($item -is [IO.FileInfo]) { $item.Directory } else { $item.Parent }
        $item = $parent
    }
}
Assert-DirectVolumePath $source
Assert-DirectVolumePath $archive

$sourceDrive = [IO.Path]::GetPathRoot($source).Substring(0, 1)
$archiveDrive = [IO.Path]::GetPathRoot($archive).Substring(0, 1)
if ($sourceDrive -notmatch '^[a-zA-Z]$' -or $archiveDrive -notmatch '^[a-zA-Z]$') {
    throw 'SQLITE_BACKUP_PROBE_REQUIRES_LOCAL_DRIVES'
}
$sourceDisk = (Get-Partition -DriveLetter $sourceDrive).DiskNumber
$archiveDisk = (Get-Partition -DriveLetter $archiveDrive).DiskNumber
if ($null -eq $sourceDisk -or $null -eq $archiveDisk -or $sourceDisk -eq $archiveDisk) {
    throw 'SQLITE_BACKUP_PROBE_DISKS_NOT_INDEPENDENT'
}

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$proof = [ordered]@{
    Contract = 'SQLITE_BACKUP_V1_ARCHIVE_ACCESS_PROBE'
    Status = 'PREVIEW'
    RunAs = $identity.Name
    RunAsSid = $identity.User.Value
    Primary = $source
    PrimaryPhysicalDisk = $sourceDisk
    ArchiveRoot = $archive
    ArchivePhysicalDisk = $archiveDisk
    AtUtc = [DateTime]::UtcNow.ToString('o')
}
if (-not $Probe) {
    $proof | ConvertTo-Json
    return
}

$stem = '.action-sqlite-probe-' + [Guid]::NewGuid().ToString('N')
$destination = Join-Path $archive ($stem + '.dst')
$temporary = Join-Path $archive ($stem + '.tmp')
$replaced = Join-Path $archive ($stem + '.previous')
$oldData = [Text.Encoding]::UTF8.GetBytes($stem + '-old')
$newData = [Text.Encoding]::UTF8.GetBytes($stem + '-replacement')

function Write-ProbeFile([string]$Path, [byte[]]$Data) {
    $stream = [IO.File]::Open($Path, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
    try {
        $stream.Write($Data, 0, $Data.Length)
        $stream.Flush($true)
    } finally {
        $stream.Dispose()
    }
}

try {
    Write-ProbeFile $destination $oldData
    $oldHash = (Get-FileHash -LiteralPath $destination -Algorithm SHA256).Hash
    Write-ProbeFile $temporary $newData
    $expectedHash = (Get-FileHash -LiteralPath $temporary -Algorithm SHA256).Hash
    [IO.File]::Replace($temporary, $destination, $replaced)
    $actualHash = (Get-FileHash -LiteralPath $destination -Algorithm SHA256).Hash
    if ($actualHash -eq $oldHash -or $actualHash -ne $expectedHash -or
        (Get-FileHash -LiteralPath $replaced -Algorithm SHA256).Hash -ne $oldHash) {
        throw 'SQLITE_BACKUP_PROBE_REPLACEMENT_VERIFICATION_FAILED'
    }

    $proof.Status = 'PASS'
    $proof.Create = 'PASS'
    $proof.Write = 'PASS'
    $proof.Replace = 'PASS'
    $proof.Read = 'PASS'
    $proof.SHA256 = $actualHash
} finally {
    foreach ($path in @($temporary, $destination, $replaced)) {
        if (Test-Path -LiteralPath $path -PathType Leaf) {
            Remove-Item -LiteralPath $path -Force
        }
    }
}
$proof | ConvertTo-Json
