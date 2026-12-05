from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
import sqlite3

import pytest

from action_tracker.operations.backup_sets import seal, write_immutable
from action_tracker.operations.storage_foundation import sha256_file
from action_tracker.operations.storage_lifecycle import create_candidate
from action_tracker.operations.storage_v5_changes import schema_hash
from action_tracker.operations.storage_v5_epoch import RecoveryError
from action_tracker.operations.storage_v52_readiness import inspect_cutover_evidence
from action_tracker.operations import storage_v52_activation as activation


@pytest.fixture
def production_activation(tmp_path, monkeypatch):
    root = tmp_path / "data-root"
    primary = root / "runtime" / "db" / "action_tracker.db"
    recovery = primary.parent / "v52-recovery"
    deployment = root / "runtime" / "deployment"
    repository = tmp_path / "independent-archive"
    config = root / "config" / "settings.yaml"
    for folder in (recovery, deployment, repository, config.parent):
        folder.mkdir(parents=True)
    config.write_text("storage: {}\n", encoding="utf-8")
    with closing(sqlite3.connect(primary)) as db, db:
        db.executescript("""
            CREATE TABLE commit_batches(commit_id TEXT, committed_at TEXT, status TEXT);
            INSERT INTO commit_batches VALUES('old-head','2026-01-01','COMMITTED');
        """)
        schema = schema_hash(db)
    release = "a" * 40
    owner = "S-1-5-32-544"
    service = "S-1-5-21-100-101-102-103"
    stat = primary.stat()
    now = datetime.now(timezone.utc)
    grant = seal({
        "contract": activation.CONTRACT, "data_root": str(root), "target_release_sha": release,
        "primary": str(primary), "recovery_scope": str(recovery), "repository": str(repository),
        "primary_file_identity": f"{stat.st_dev}:{stat.st_ino}", "business_commit": "old-head",
        "schema_sha256": schema, "configuration_sha256": sha256_file(config), "approval_reference": "approved-test",
        "writer_sid": service, "window_start": (now - timedelta(hours=1)).isoformat(),
        "window_end": (now + timedelta(hours=1)).isoformat(), "repository_id": "b" * 64,
        "primary_disk_id": "physical-1", "archive_disk_id": "physical-2",
    })
    write_immutable(deployment / "storage-v52-activation.json", grant)
    write_immutable(deployment / "active.json", {
        "data_root": str(root), "code_sha": release, "configuration_sha256": sha256_file(config),
        "storage_v52_activation_sha256": grant["document_sha256"],
    })
    host = {
        "sid": service, "elevated": False,
        "controls": [{"owner": owner, "protected": True, "writers": [owner, "S-1-5-18"]}
                     for _ in range(3)],
        "ancestors": [{"owner": owner, "writers": [owner]}],
        "data_acl": [{"owner": owner, "writers": [owner, service], "denials": []} for _ in range(4)],
        "primary": {"filesystem": "NTFS", "disk_id": "physical-1", "disk_number": 1},
        "archive": {"filesystem": "NTFS", "disk_id": "physical-2", "disk_number": 2},
    }
    monkeypatch.setattr(activation, "observe_windows_host", lambda paths: host)
    monkeypatch.setattr(activation, "_check_release", lambda active, grant: None)
    monkeypatch.setattr(activation, "probe_archive_identity", lambda paths, grant: grant["repository_id"])
    return root, primary, config, deployment, host


def test_production_activation_is_a_read_only_binding_check(production_activation):
    root, primary, _, _, _ = production_activation
    before = sha256_file(primary)
    result = activation.inspect_production_activation(root)
    assert result["status"] == "PASS" and result["business_commit"] == "old-head"
    assert result["production_cutover_authorized"] is False
    assert sha256_file(primary) == before


@pytest.mark.parametrize("change, error", [
    ("identity", "WRITER_IDENTITY_MISMATCH"),
    ("admin_token", "WRITER_IDENTITY_MISMATCH"),
    ("control_writer", "CONTROL_ACL_UNSAFE"),
    ("ancestor_writer", "ANCESTOR_REPLACEMENT_UNSAFE"),
    ("legacy_writer", "PRIMARY_OR_ARCHIVE_WRITER_ACL_UNSAFE"),
    ("writer_denied", "PRIMARY_OR_ARCHIVE_WRITER_ACL_UNSAFE"),
    ("same_disk", "ARCHIVE_DISK_NOT_INDEPENDENT"),
    ("head", "PRIMARY_HEAD_CHANGED"),
    ("configuration", "RUNTIME_CONFIGURATION_CHANGED"),
    ("grant", "DOCUMENT_DIGEST_MISMATCH"),
])
def test_production_activation_rejects_drift(production_activation, change, error):
    root, primary, config, deployment, host = production_activation
    if change == "identity":
        host["sid"] = "S-1-5-21-100-101-102-999"
    elif change == "admin_token":
        host["elevated"] = True
    elif change == "control_writer":
        host["controls"][0]["writers"].append(host["sid"])
    elif change == "ancestor_writer":
        host["ancestors"][0]["writers"].append(host["sid"])
    elif change == "legacy_writer":
        host["data_acl"][0]["writers"].append("S-1-5-21-100-101-102-234")
    elif change == "writer_denied":
        host["data_acl"][0]["denials"].append(host["sid"])
    elif change == "same_disk":
        host["archive"]["disk_number"] = host["primary"]["disk_number"]
    elif change == "head":
        with closing(sqlite3.connect(primary)) as db, db:
            db.execute("UPDATE commit_batches SET commit_id='new-head'")
    elif change == "configuration":
        config.write_text("storage: {mutated: true}\n", encoding="utf-8")
    elif change == "grant":
        grant = deployment / "storage-v52-activation.json"
        grant.write_bytes(grant.read_bytes().replace(b"approved-test", b"unapproved-test"))
    with pytest.raises(RuntimeError, match=error):
        activation.inspect_production_activation(root)


@pytest.mark.skipif(shutil.which("powershell.exe") is None, reason="native Windows ACL probe")
def test_ancestor_scan_only_ignores_delete_on_the_volume_root(tmp_path, monkeypatch):
    run = activation.subprocess.run
    root = Path(tmp_path.anchor)

    def observe_masks(command, **options):
        script = command[-1]
        start = script.index("$ancestors=@(")
        finish = script.index("[pscustomobject]@{sid=", start)
        probe = """
function ReadAcl($path, $mask) {
    [pscustomobject]@{path=$path; mask=$mask}
}
$above=@{}
$above[$env:ACTION_V52_ACL_DIRECTORY]=1
$above[[IO.Path]::GetPathRoot($env:ACTION_V52_ACL_DIRECTORY)]=1
"""
        command[-1] = probe + script[start:finish] + '$ancestors | ConvertTo-Json -Compress'
        return run(command, **options)

    monkeypatch.setattr(activation.subprocess, "run", observe_masks)
    paths = activation.ActivationPaths(tmp_path, tmp_path, tmp_path, tmp_path, tmp_path, tmp_path, tmp_path)
    evidence = activation.observe_windows_host(paths)
    assert {Path(item["path"]): item["mask"] for item in evidence} == {
        root: 0x500C0040,
        tmp_path: 0x500D0040,
    }


def test_cutover_evidence_missing_does_not_change_candidate_files(tmp_path):
    scope = tmp_path / "isolated"
    create_candidate(scope, protected_roots=[])
    before = {item.name for item in scope.iterdir()}
    result = inspect_cutover_evidence(scope)
    assert result["status"] == "BLOCKED"
    assert "PRESSURE_MATRIX_INCOMPLETE" in result["defects"]
    assert result["production_cutover_authorized"] is False
    assert {item.name for item in scope.iterdir()} == before


def test_cutover_evidence_rejects_duplicate_transactions(tmp_path):
    scope = tmp_path / "isolated"
    create_candidate(scope, protected_roots=[])
    prior = {"epoch_id": "old", "sequence": 20, "database_id": "candidate"}
    successor = {"epoch_id": "new", "sequence": 0, "database_id": "candidate"}
    write_immutable(scope / "cycle-01.json", {"cycle": 1, "previous": prior, "active": successor})
    for number in (1, 2):
        head = {**prior, "sequence": number, "tx_id": "same-transaction"}
        write_immutable(scope / f"commit-01-{number:02d}.json", {"head": head})
    with pytest.raises(RecoveryError, match="DUPLICATE_OR_UNBOUND"):
        inspect_cutover_evidence(scope)
