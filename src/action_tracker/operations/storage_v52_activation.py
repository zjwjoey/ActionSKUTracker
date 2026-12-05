"""Read-only validation of an owner-pinned V5.2 production activation grant."""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

from .backup_sets import digest, read_json, safe_path, seal, validate_seal, write_immutable
from .kopia_backend import BackendConfig, BackendCredentials, KopiaBackend
from .kopia_connectivity import subprocess_environment
from .kopia_private_credentials import local_password
from .storage_foundation import read_database, sha256_file
from .storage_v5_capacity import Budget
from .storage_v5_changes import HEAD_TABLE, schema_hash
from .storage_v5_epoch import (
    HEAD_DDL, Epoch, RecoveryError, business_head, epoch_lock, head, no_failpoint,
)
from .storage_v52_fingerprint import persistent_table_fingerprints


CONTRACT = "ACTION_V52_PRODUCTION_ACTIVATION_V1"
ADOPTION = "ACTION_V52_PRODUCTION_ADOPTION_V1"
TRUSTED_ADMINS = {"S-1-5-18", "S-1-5-32-544"}
SHA256 = re.compile(r"[a-f0-9]{64}\Z")
SID = re.compile(r"S-1-(?:[0-9]+-)+[0-9]+\Z")


@dataclass(frozen=True)
class ActivationPaths:
    root: Path
    deployment: Path
    active: Path
    grant: Path
    primary: Path
    state: Path
    repository: Path


def _required_path(value, *, file):
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise RecoveryError("V52_ACTIVATION_ABSOLUTE_PATH_REQUIRED")
    path = safe_path(Path(value), file=file)
    if not file and not path.is_dir():
        raise RecoveryError("V52_ACTIVATION_DIRECTORY_UNAVAILABLE")
    return path


def read_pinned_grant(root: Path):
    root = safe_path(root, file=False)
    deployment = safe_path(root / "runtime" / "deployment", file=False)
    active_file = safe_path(deployment / "active.json")
    active = read_json(active_file)
    if not isinstance(active, dict):
        raise RecoveryError("V52_ACTIVATION_DEPLOYMENT_MANIFEST_INVALID")
    expected = active.get("storage_v52_activation_sha256")
    if not isinstance(expected, str) or not SHA256.fullmatch(expected):
        raise RecoveryError("V52_ACTIVATION_GRANT_NOT_PINNED")
    grant_file = safe_path(deployment / "storage-v52-activation.json")
    grant = validate_seal(read_json(grant_file), CONTRACT)
    if grant["document_sha256"] != expected:
        raise RecoveryError("V52_ACTIVATION_GRANT_PIN_MISMATCH")
    if (_required_path(active.get("data_root"), file=False) != root
            or _required_path(grant.get("data_root"), file=False) != root
            or active.get("code_sha") != grant.get("target_release_sha")
            or not isinstance(grant.get("target_release_sha"), str)
            or not re.fullmatch(r"[a-f0-9]{40}", grant["target_release_sha"])):
        raise RecoveryError("V52_ACTIVATION_RELEASE_BINDING_MISMATCH")
    primary = _required_path(grant.get("primary"), file=True)
    state = _required_path(grant.get("recovery_scope"), file=False)
    repository = _required_path(grant.get("repository"), file=False)
    if (primary != safe_path(root / "runtime" / "db" / "action_tracker.db")
            or state != safe_path(primary.parent / "v52-recovery", file=False)
            or repository.is_relative_to(root) or root.is_relative_to(repository)):
        raise RecoveryError("V52_ACTIVATION_UNEXPECTED_STORAGE_LAYOUT")
    return ActivationPaths(root, deployment, active_file, grant_file, primary, state, repository), grant


def _check_release(active, grant):
    checkout = _required_path(active.get("source_checkout"), file=False)
    if checkout != Path(__file__).resolve().parents[3]:
        raise RecoveryError("V52_ACTIVATION_RUNNING_RELEASE_PATH_MISMATCH")
    env = subprocess_environment()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    for args, expected in ((["rev-parse", "HEAD"], grant["target_release_sha"]),
                           (["status", "--porcelain"], "")):
        result = subprocess.run(
            ["git", "-C", str(checkout), *args], env=env, capture_output=True,
            encoding="utf-8", timeout=45,
        )
        if result.returncode or result.stdout.strip() != expected:
            raise RecoveryError("V52_ACTIVATION_RUNNING_RELEASE_UNVERIFIED")


def observe_windows_host(paths: ActivationPaths):
    """Obtain facts from Windows, never from values passed in the grant."""
    if os.name != "nt":
        raise RecoveryError("V52_ACTIVATION_REQUIRES_WINDOWS_HOST")
    script = r"""
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false)
$identity=[Security.Principal.WindowsIdentity]::GetCurrent()
$principal=[Security.Principal.WindowsPrincipal]::new($identity)
$sid=[Security.Principal.SecurityIdentifier]

function StorageIdentity([string]$path) {
    $drive=[IO.Path]::GetPathRoot($path)
    if($drive -notmatch '^[A-Za-z]:\\$') { throw 'Expected a local drive' }
    $volume=Get-Volume -DriveLetter $drive[0]
    $partition=Get-Partition -DriveLetter $drive[0]
    $disk=Get-Disk -Number $partition.DiskNumber
    [pscustomobject]@{filesystem=$volume.FileSystem; disk_number=$disk.Number; disk_id=$disk.UniqueId}
}
function ReadAcl([string]$path, [long]$mask, [bool]$includeInheritedTargets=$false) {
    $acl=Get-Acl -LiteralPath $path
    $rules=@($acl.GetAccessRules($true,$true,$sid) | Where-Object {
        ($includeInheritedTargets -or
         -not ($_.PropagationFlags -band [Security.AccessControl.PropagationFlags]::InheritOnly)) -and
        ([long]$_.FileSystemRights -band $mask)
    })
    $writers=@($rules | Where-Object AccessControlType -eq 'Allow' | ForEach-Object {$_.IdentityReference.Value})
    $denials=@($rules | Where-Object AccessControlType -eq 'Deny' | ForEach-Object {$_.IdentityReference.Value})
    [pscustomobject]@{owner=$acl.GetOwner($sid).Value; protected=$acl.AreAccessRulesProtected;
                      writers=$writers; denials=$denials}
}
$controls=@(@($env:ACTION_V52_ACL_DIRECTORY,$env:ACTION_V52_ACTIVE,$env:ACTION_V52_GRANT) |
             ForEach-Object { ReadAcl $_ 0x500D0156 })
$writerPaths=@((Split-Path -LiteralPath $env:ACTION_V52_PRIMARY),$env:ACTION_V52_PRIMARY,
               $env:ACTION_V52_STATE,$env:ACTION_V52_ARCHIVE)
foreach($suffix in @('-wal','-shm','-journal')) {
    $sidecar=$env:ACTION_V52_PRIMARY+$suffix
    if(Test-Path -LiteralPath $sidecar -PathType Leaf) { $writerPaths+=@($sidecar) }
}
$dataAcl=@($writerPaths | ForEach-Object { ReadAcl $_ 0x500D0156 $true })
$above=@{}
foreach($leaf in @($env:ACTION_V52_ACL_DIRECTORY,$writerPaths[0],$env:ACTION_V52_ARCHIVE)) {
    $parent=[IO.Directory]::GetParent($leaf)
    while($null -ne $parent) {
        $above[$parent.FullName]=1
        $parent=$parent.Parent
    }
}
$ancestors=@($above.Keys | ForEach-Object {
    $directory=[IO.DirectoryInfo]::new($_)
    # A volume root has no parent entry to delete. Always check DeleteChild,
    # WriteDac, WriteOwner and the relevant generic rights on the root itself.
    $replaceMask=0x500D0040
    if ($null -eq $directory.Parent) { $replaceMask=0x500C0040 }
    ReadAcl $directory.FullName $replaceMask
})
[pscustomobject]@{sid=$identity.User.Value; elevated=$principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator);
                  controls=$controls; data_acl=$dataAcl; ancestors=$ancestors; primary=(StorageIdentity $env:ACTION_V52_PRIMARY);
                  archive=(StorageIdentity $env:ACTION_V52_ARCHIVE)} | ConvertTo-Json -Depth 6 -Compress
"""
    env = subprocess_environment()
    env.update(ACTION_V52_ACL_DIRECTORY=str(paths.deployment), ACTION_V52_ACTIVE=str(paths.active),
               ACTION_V52_GRANT=str(paths.grant), ACTION_V52_PRIMARY=str(paths.primary), ACTION_V52_STATE=str(paths.state),
               ACTION_V52_ARCHIVE=str(paths.repository))
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        env=env, capture_output=True, encoding="utf-8", timeout=60,
    )
    if result.returncode:
        raise RecoveryError("V52_ACTIVATION_HOST_EVIDENCE_UNAVAILABLE")
    try:
        return json.loads(result.stdout)
    except ValueError:
        raise RecoveryError("V52_ACTIVATION_HOST_EVIDENCE_INVALID") from None


def _check_host(evidence, grant):
    service = grant.get("writer_sid")
    if (not isinstance(service, str) or not SID.fullmatch(service) or service in TRUSTED_ADMINS
            or evidence.get("sid") != service or evidence.get("elevated") is not False):
        raise RecoveryError("V52_ACTIVATION_WRITER_IDENTITY_MISMATCH")
    controls = evidence.get("controls")
    if not isinstance(controls, list) or len(controls) != 3:
        raise RecoveryError("V52_ACTIVATION_CONTROL_ACL_UNAVAILABLE")
    for acl in controls:
        if (acl.get("owner") not in TRUSTED_ADMINS or acl.get("protected") is not True
                or not isinstance(acl.get("writers"), list)
                or not set(acl["writers"]).issubset(TRUSTED_ADMINS)):
            raise RecoveryError("V52_ACTIVATION_CONTROL_ACL_UNSAFE")
    ancestors, data_acl = evidence.get("ancestors"), evidence.get("data_acl")
    if not isinstance(ancestors, list) or not ancestors or not isinstance(data_acl, list) or len(data_acl) < 4:
        raise RecoveryError("V52_ACTIVATION_WRITER_ACL_UNAVAILABLE")
    for acl in ancestors:
        if (acl.get("owner") not in TRUSTED_ADMINS or not isinstance(acl.get("writers"), list)
                or not set(acl["writers"]).issubset(TRUSTED_ADMINS)):
            raise RecoveryError("V52_ACTIVATION_ANCESTOR_REPLACEMENT_UNSAFE")
    allowed = {*TRUSTED_ADMINS, service}
    for acl in data_acl:
        if (acl.get("owner") not in allowed or not isinstance(acl.get("writers"), list)
                or not set(acl["writers"]).issubset(allowed) or service not in acl["writers"]
                or acl.get("denials") != []):
            raise RecoveryError("V52_ACTIVATION_PRIMARY_OR_ARCHIVE_WRITER_ACL_UNSAFE")
    primary, archive = evidence["primary"], evidence["archive"]
    if (primary["disk_number"] == archive["disk_number"] or primary["disk_id"] == archive["disk_id"]
            or any(not isinstance(disk["disk_id"], str) or not disk["disk_id"].strip()
                   or disk["filesystem"] != "NTFS" for disk in (primary, archive))
            or primary["disk_id"] != grant.get("primary_disk_id")
            or archive["disk_id"] != grant.get("archive_disk_id")):
        raise RecoveryError("V52_ACTIVATION_ARCHIVE_DISK_NOT_INDEPENDENT")


def archive_client(paths: ActivationPaths, grant, workspace, *, timeout_seconds):
    executable = _required_path(grant.get("kopia_executable"), file=True)
    credential = safe_path(paths.state / "credentials" / "archive.dpapi")
    if (sha256_file(executable) != grant.get("kopia_executable_sha256")
            or sha256_file(credential) != grant.get("archive_credential_sha256")):
        raise RecoveryError("V52_ACTIVATION_ARCHIVE_EXECUTABLE_OR_CREDENTIAL_CHANGED")
    return KopiaBackend(
        BackendConfig(enabled=True, provider="filesystem", repository_path=str(paths.repository),
                      expected_repository_id=grant["repository_id"], cli_path=str(executable),
                      timeout_seconds=timeout_seconds, content_cache_limit_mib=0, metadata_cache_limit_mib=32),
        BackendCredentials(password=local_password(credential, provider="filesystem")), workspace,
    )


def probe_archive_identity(paths: ActivationPaths, grant):
    expected = grant["repository_id"]
    with TemporaryDirectory(prefix="archive-probe-", dir=paths.state) as workspace:
        backend = archive_client(paths, grant, Path(workspace) / "client", timeout_seconds=60)
        try:
            observed = backend.connect(readonly=True)
            if observed.get("repository_id") != expected or observed.get("readonly") is not True:
                raise RecoveryError("V52_ACTIVATION_ARCHIVE_IDENTITY_MISMATCH")
        finally:
            backend.disconnect()
    return expected


def _verify_window(grant):
    if not isinstance(grant.get("approval_reference"), str) or not grant["approval_reference"].strip():
        raise RecoveryError("V52_ACTIVATION_APPROVAL_REFERENCE_REQUIRED")
    try:
        start = datetime.fromisoformat(grant["window_start"])
        end = datetime.fromisoformat(grant["window_end"])
        now = datetime.now(timezone.utc)
        if not start <= now < end:
            raise ValueError
    except (ValueError, TypeError, KeyError):
        raise RecoveryError("V52_ACTIVATION_OUTSIDE_APPROVED_WINDOW") from None


def _verify_primary_file(paths, grant):
    identity = safe_path(paths.primary).stat()
    if grant.get("primary_file_identity") != f"{identity.st_dev}:{identity.st_ino}":
        raise RecoveryError("V52_ACTIVATION_PRIMARY_FILE_IDENTITY_MISMATCH")


def _verify_adoption_authority(paths, grant):
    _verify_window(grant)
    return verify_production_authority(paths, grant)


def verify_production_authority(paths, grant):
    """Revalidate the deployed identity after the one-time installation window."""
    repository_id = grant.get("repository_id")
    if not isinstance(repository_id, str) or not SHA256.fullmatch(repository_id):
        raise RecoveryError("V52_ACTIVATION_REPOSITORY_ID_INVALID")
    if (not isinstance(grant.get("business_commit"), str) or not grant["business_commit"].strip()
            or not isinstance(grant.get("schema_sha256"), str) or not SHA256.fullmatch(grant["schema_sha256"])):
        raise RecoveryError("V52_ACTIVATION_EXPECTED_HEAD_INVALID")
    _check_host(observe_windows_host(paths), grant)
    _verify_primary_file(paths, grant)
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = paths.primary.with_name(paths.primary.name + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            safe_path(sidecar)
    active = read_json(paths.active)
    configuration = safe_path(paths.root / "config" / "settings.yaml")
    if not isinstance(active, dict) or sha256_file(configuration) != grant.get("configuration_sha256") or (
            active.get("configuration_sha256") != grant.get("configuration_sha256")
            or active.get("storage_v52_activation_sha256") != grant["document_sha256"]):
        raise RecoveryError("V52_ACTIVATION_RUNTIME_CONFIGURATION_CHANGED")
    _check_release(active, grant)
    return probe_archive_identity(paths, grant)


def _verify_adoption_source(database, grant, *, started=False):
    ddl = database.execute(
        "SELECT sql FROM main.sqlite_schema WHERE type='table' AND name=?", (HEAD_TABLE,)
    ).fetchone()
    if ddl is not None:
        if not started or ddl[0] != HEAD_DDL:
            raise RecoveryError("V52_ACTIVATION_UNEXPECTED_EXISTING_EPOCH")
        observed = head(database)
        if (observed["database_id"] != grant["database_id"] or observed["sequence"] != 0
                or observed["tx_id"] != "baseline"):
            raise RecoveryError("V52_ACTIVATION_EXISTING_EPOCH_NOT_INITIAL")
    commit = business_head(database)
    schema = schema_hash(database, exclude_recovery_head=ddl is not None)
    if commit != grant["business_commit"] or schema != grant["schema_sha256"]:
        raise RecoveryError("V52_ACTIVATION_PRIMARY_HEAD_CHANGED")


def inspect_production_activation(root: Path):
    """Verify the pre-adoption identity. This never creates a writer or a repository."""
    paths, grant = read_pinned_grant(root)
    observed_repository = _verify_adoption_authority(paths, grant)
    with read_database(paths.primary) as database:
        database.execute("BEGIN")
        _verify_adoption_source(database, grant)
    return {"status": "PASS", "result": "ACTIVATION_BINDINGS_VERIFIED",
            "business_commit": grant["business_commit"], "schema_sha256": grant["schema_sha256"],
            "primary": str(paths.primary), "scope": str(paths.state),
            "repository": str(paths.repository), "repository_id": observed_repository,
            "release_sha": grant["target_release_sha"], "grant_sha256": grant["document_sha256"],
            "production_cutover_authorized": False}


class _ProductionBootstrapEpoch(Epoch):
    def __init__(self, paths):
        scope = paths.primary.parent
        self._configure_layout(scope, paths.state, budget=Budget(scope),
                               transaction_reservation=64 * 1024**2, existing_database=paths.primary)

    def transaction(self, **_):
        raise RecoveryError("V52_ADOPTION_CANNOT_OPEN_BUSINESS_WRITER")


def _adoption_fingerprints(database):
    tables = persistent_table_fingerprints(database)
    tables.pop(HEAD_TABLE, None)
    return {"legacy_table_count": sum(table["included"] for table in tables.values()),
            "legacy_tables_sha256": digest(tables)}


def bootstrap_production_epoch(root: Path, *, failpoint=no_failpoint):
    """Build the original PRIMARY's recovery baseline during the approved window."""
    paths, grant = read_pinned_grant(root)
    database_id = grant.get("database_id")
    if not isinstance(database_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", database_id):
        raise RecoveryError("V52_ACTIVATION_DATABASE_ID_REQUIRED")
    _verify_adoption_authority(paths, grant)
    intent_file = paths.state / "production-adoption-intent.json"
    receipt_file = paths.state / "production-adoption-receipt.json"
    initial = {"contract": ADOPTION, "phase": "intent", "grant_sha256": grant["document_sha256"],
               "primary_file_identity": grant["primary_file_identity"], "database_id": database_id,
               "business_commit": grant["business_commit"], "repository_id": grant["repository_id"]}
    with epoch_lock(paths.state / "production-adoption.lock"):
        started = intent_file.exists()
        prior = validate_seal(read_json(safe_path(intent_file)), ADOPTION) if started else None
        if prior and any(prior.get(key) != value for key, value in initial.items()):
            raise RecoveryError("V52_ACTIVATION_INTENT_MISMATCH")
        _verify_primary_file(paths, grant)
        epoch = _ProductionBootstrapEpoch(paths)
        intent = None

        def verify_initial(database):
            nonlocal intent
            _verify_adoption_source(database, grant, started=started)
            intent = seal({**initial, **_adoption_fingerprints(database)})
            if prior and intent != prior:
                raise RecoveryError("V52_ACTIVATION_LEGACY_DATA_CHANGED")
            _verify_window(grant)
            write_immutable(intent_file, intent)

        baseline = epoch.initialize(
            database_id=database_id, failpoint=failpoint, verify_initial=verify_initial,
        )
        with read_database(epoch.base, immutable=True) as database:
            copied = _adoption_fingerprints(database)
            if (head(database) != baseline["head"]
                    or any(intent[key] != value for key, value in copied.items())):
                raise RecoveryError("V52_ACTIVATION_BASELINE_DATA_CHANGED")
        receipt = seal({"contract": ADOPTION, "phase": "baseline-ready",
                        "intent_sha256": intent["document_sha256"], "head": baseline["head"],
                        "baseline_sha256": baseline["sha256"], "baseline_id": baseline["baseline_id"], **copied})
        write_immutable(receipt_file, receipt)
        return receipt
