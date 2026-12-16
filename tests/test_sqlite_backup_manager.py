from datetime import date, timedelta
import json
from pathlib import Path
import sqlite3

import pytest

from action_tracker.database.storage_ledger import initialize_storage_ledger, record_storage_commit
from action_tracker.operations import backup_manager
from action_tracker.operations.backup_manager import BackupManager
from action_tracker.operations.storage_foundation import StorageError


@pytest.fixture
def manager(tmp_path):
    path = tmp_path / "primary.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE schema_metadata(key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO schema_metadata VALUES
              ('schema_family','ACTION_SQLITE_DATA'), ('schema_version','2.0.0'),
              ('database_role','PRIMARY'), ('database_id','fixture-database');
            CREATE TABLE commit_batches(commit_id TEXT PRIMARY KEY, base_commit_id TEXT, committed_at TEXT, status TEXT);
            INSERT INTO commit_batches VALUES ('first', NULL, '2026-12-08', 'COMMITTED');
            CREATE TABLE products(id INTEGER PRIMARY KEY);
            CREATE TABLE details(product_id INTEGER REFERENCES products(id));
        """)
        db.execute("BEGIN IMMEDIATE")
        initialize_storage_ledger(db)
    return BackupManager(path, tmp_path / "archive", reserve_bytes=0)


def test_verified_rotation_and_same_day_reuse(manager):
    first = manager.run(date(2026, 12, 8))
    assert manager.run(date(2026, 12, 8))["reused"]
    second = manager.run(date(2026, 12, 9))
    assert second["backup_id"] != first["backup_id"]
    assert manager.verify(second["backup_id"]) == second
    assert not manager._paths(first["backup_id"])[1].exists()


def test_companion_failure_preserves_previous_backup_and_pointer(manager):
    first = manager.run(date(2026, 12, 8))
    def fail(_manifest):
        raise StorageError('PROJECTION_NOT_SYNCED_TO_BACKUP')
    manager.companion_publisher = fail
    with pytest.raises(StorageError, match='PROJECTION_NOT_SYNCED_TO_BACKUP'):
        manager.run(date(2026, 12, 9))
    assert manager._current() == [first['backup_id']]
    assert manager.verify(first['backup_id']) == first
    assert manager._paths(first['backup_id'])[1].exists()
    manager.reconcile()
    assert manager._current() == [first['backup_id']]


def test_same_day_reuse_requires_companion(manager):
    manager.run(date(2026, 12, 8))
    def fail(_manifest):
        raise StorageError('PROJECTION_COMPANION_MISSING')
    manager.companion_publisher = fail
    with pytest.raises(StorageError, match='PROJECTION_COMPANION_MISSING'):
        manager.run(date(2026, 12, 8))


def test_formal_write_receipt_rejects_missing_projection_companion(manager, tmp_path):
    from action_tracker.operations.batch_staging import managed_recovery_receipt
    manager.run(date.today())
    cfg = {'sqlite_backup_v1': {'enabled': True, 'archive_root': str(manager.root),
                               'source_db': str(manager.source), 'preserve_projection_materials': True},
           'paths': {'master': tmp_path/'master.xlsx', 'state': tmp_path/'state'}}
    with pytest.raises(StorageError, match='PROJECTION_COMPANION_MISSING'):
        managed_recovery_receipt(cfg, manager.source)
    cfg['sqlite_backup_v1']['preserve_projection_materials'] = 'true'
    with pytest.raises(StorageError, match='PROJECTION_POLICY_INVALID'):
        managed_recovery_receipt(cfg, manager.source)


def test_snapshot_commit_is_read_from_the_copy(manager, monkeypatch):
    copy = backup_manager.copy_database_pages

    def concurrent_write(source, destination, **kwargs):
        with sqlite3.connect(manager.source) as writer:
            writer.execute("INSERT INTO commit_batches VALUES ('second','first','2026-12-09','COMMITTED')")
            record_storage_commit(writer, batch_id="batch-2", payload_hash="a" * 64,
                                  source_type="fixture", base_commit_id="first", commit_id="second",
                                  schema_hash="b" * 64, evidence_hash="c" * 64, replayability="APPROVED")
        copy(source, destination, **kwargs)

    monkeypatch.setattr(backup_manager, "copy_database_pages", concurrent_write)
    receipt = manager.run(date(2026, 12, 8))
    assert receipt["latest_commit_id"] == "second"
    assert receipt["covered_batches"] == {"batch-2": "a" * 64}
    assert receipt["commit_sequence"] == 1


def test_foreign_key_failure_keeps_last_good_backup(manager):
    first = manager.run(date(2026, 12, 8))
    with sqlite3.connect(manager.source) as db:
        db.execute("INSERT INTO details VALUES (42)")
    with pytest.raises(StorageError, match="BACKUP_FOREIGN_KEYS_FAILED"):
        manager.run(date(2026, 12, 9))
    assert manager.verify(first["backup_id"]) == first
    manager.reconcile()
    assert list((manager.root / "staging").iterdir()) == []
    assert manager._current() == [first["backup_id"]]


def test_pointer_failure_keeps_previous_then_recovers(manager, monkeypatch):
    first = manager.run(date(2026, 12, 8))
    publish = backup_manager._publish_json

    def fail_pointer(path, payload):
        if path == manager.current_path:
            raise OSError("simulated pointer replacement failure")
        publish(path, payload)

    with monkeypatch.context() as patch:
        patch.setattr(backup_manager, "_publish_json", fail_pointer)
        with pytest.raises(OSError, match="simulated"):
            manager.run(date(2026, 12, 9))
    assert manager._current() == [first["backup_id"]]
    assert manager.verify(first["backup_id"]) == first
    second = manager.run(date(2026, 12, 9))
    assert manager._current() == [second["backup_id"]]
    assert len(list((manager.root / "backups").glob("*.sqlite3"))) == 1


def test_retirement_failure_is_resumable_after_pointer_switch(manager, monkeypatch):
    first = manager.run(date(2026, 12, 8))
    reconcile = manager._reconcile

    def fail_retirement(ids, **kwargs):
        if ids != [first["backup_id"]]:
            raise OSError("simulated retirement failure")
        reconcile(ids, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(manager, "_reconcile", fail_retirement)
        with pytest.raises(OSError, match="simulated"):
            manager.run(date(2026, 12, 9))
    second_id, = manager._current()
    assert manager.verify(second_id)["business_date"] == "2026-12-09"
    assert manager._paths(first["backup_id"])[1].exists()
    manager.reconcile()
    assert not manager._paths(first["backup_id"])[1].exists()
    assert not manager.pending_path.exists()


def test_disk_budget_and_lock_preserve_existing_snapshot(manager, monkeypatch):
    first = manager.run(date(2026, 12, 8))
    with backup_manager._exclusive_lock(manager.root / "locks" / "backup.lock"):
        with pytest.raises(StorageError, match="BACKUP_ALREADY_RUNNING"):
            manager.run(date(2026, 12, 9))
    monkeypatch.setattr(backup_manager.shutil, "disk_usage", lambda path: type("Usage", (), {"free": 0})())
    with pytest.raises(StorageError, match="BACKUP_DISK_BUDGET_EXCEEDED"):
        manager.run(date(2026, 12, 9))
    assert manager.verify(first["backup_id"]) == first



def test_unledgered_business_write_blocks_backup(manager):
    first = manager.run(date(2026, 12, 8))
    with sqlite3.connect(manager.source) as db:
        db.execute("INSERT INTO commit_batches VALUES ('second','first','2026-12-09','COMMITTED')")
    with pytest.raises(StorageError, match="STORAGE_COMMIT_NOT_RECORDED"):
        manager.run(date(2026, 12, 9))
    assert manager.verify(first["backup_id"]) == first



def test_staging_and_same_transaction_coverage(manager, tmp_path):
    from action_tracker.operations.backup_restore import BackupRestoreManager
    from action_tracker.operations.batch_recovery import BatchRecovery
    from action_tracker.operations.batch_staging import BatchCoverageManager, BatchStagingManager

    manager.keep = 2
    first = manager.run(date(2026, 12, 8))
    stages = BatchStagingManager(tmp_path / "batches")
    input_args = dict(batch_id="source/run/2", source_type="fixture", base_commit_id="first",
                      payload={"approved_value": "foo"}, qa_evidence={"qa": "PASS"},
                      source_manifest={"source_hash": "example"})
    batch = stages.stage(**input_args)
    assert stages.stage(**input_args) == batch
    with pytest.raises(StorageError, match="STORAGE_BATCH_PAYLOAD_CONFLICT"):
        stages.stage(**{**input_args, "payload": {"approved_value": "other"}})

    def write_business(db):
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT INTO commit_batches VALUES ('second','first','2026-12-09','COMMITTED')")
        db.execute("INSERT INTO products VALUES (7)")
        batch.record(db, commit_id="second", schema_hash=first["schema_hash"])

    with sqlite3.connect(manager.source) as db:
        write_business(db)
        db.rollback()
    with sqlite3.connect(manager.source) as db:
        assert db.execute("SELECT COUNT(*) FROM products").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM storage_commit_ledger").fetchone() == (0,)
        write_business(db)

    coverage = BatchCoverageManager(manager, stages)
    with pytest.raises(StorageError, match="STORAGE_BATCH_NOT_BACKED_UP"):
        coverage.verify_current(batch.batch_id)
    assert batch.directory.is_dir()
    latest = manager.run(date(2026, 12, 9))
    assert coverage.verify_current(batch.batch_id)["backup_id"] == latest["backup_id"]
    with pytest.raises(StorageError, match="STORAGE_BATCH_NOT_BACKED_UP"):
        coverage.verify_retained(batch.batch_id)
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / "recovery"), stages)
    payload = batch.directory / "payload.json"
    unpublished = tmp_path / "quarantined-payload.json"
    payload.rename(unpublished)
    with pytest.raises(StorageError, match="STORAGE_STAGED_FILE_UNSAFE"):
        recovery.plan(backup_id=first["backup_id"])
    assert recovery.plan(backup_id=latest["backup_id"])["confirmed"] == []
    assert (batch.directory / "qa_evidence.json").is_file()
    unpublished.rename(payload)
    new = manager.run(date(2026, 12, 10))
    proof = coverage.verify_retained(batch.batch_id)
    assert [copy["backup_id"] for copy in proof["retained_backups"]] == [new["backup_id"], latest["backup_id"]]
    assert proof["commit_id"] == "second"

    with coverage.hold_retained(batch.batch_id, expected_payload_sha256=batch.payload_hash) as held:
        assert held == proof
        with pytest.raises(StorageError, match="BACKUP_ALREADY_RUNNING"):
            manager.run(date(2026, 12, 11))
        with pytest.raises(StorageError, match="BACKUP_ALREADY_RUNNING"):
            stages.stage(**input_args)
    payload.rename(unpublished)
    with coverage.hold_retained(batch.batch_id, expected_payload_sha256=batch.payload_hash) as held:
        assert held == proof
    unpublished.rename(payload)

    payload = batch.directory / "payload.json"
    payload.write_text('{"approved_value":"tampered"}', encoding="utf-8")
    with pytest.raises(StorageError, match="STORAGE_STAGED_BATCH_DAMAGED"):
        coverage.verify_current(batch.batch_id)


def test_independent_restore_checks_identity_and_never_replaces_a_file(manager, tmp_path):
    from action_tracker.operations.backup_restore import BackupRestoreManager

    current = manager.run(date(2026, 12, 8))
    restore = BackupRestoreManager(manager, tmp_path / "restores")
    assert restore.preview("candidate.sqlite3")["backup_id"] == current["backup_id"]
    receipt = restore.restore("candidate.sqlite3")
    assert receipt["latest_commit_id"] == current["latest_commit_id"]
    assert receipt["database_id"] == current["database_id"]
    assert receipt["critical_fingerprints"]["commit_batches"]["rows"] == 1
    with pytest.raises(StorageError, match="RESTORE_TARGET_EXISTS"):
        restore.restore("candidate.sqlite3")
    with pytest.raises(StorageError, match="RESTORE_ROOT_OVERLAPS"):
        BackupRestoreManager(manager, manager.root / "restores")


def test_backed_up_payload_cleanup_uses_approved_quarantine_and_purge(manager, tmp_path):
    from action_tracker.operations import cleanup_executor as cleanup
    from action_tracker.operations.batch_staging import BatchStagingManager

    first = manager.run(date(2026, 12, 8))
    staging = BatchStagingManager(manager.root / "batches")
    batch = staging.stage(batch_id="approved-1", source_type="fixture", base_commit_id="first",
                          payload={"approved_value": "bar"}, qa_evidence={"qa": "PASS"},
                          source_manifest={"source": "synthetic"})
    payload = batch.directory / "payload.json"
    release_path = tmp_path / "retention.json"
    release_path.write_text(json.dumps({"contract": "ACTION_BATCH_PAYLOAD_RETENTION_RELEASE_V1",
        "payload_only": True, "business_retention_released": True, "batch_id": batch.batch_id,
        "path": str(payload), "file_id": cleanup.identity(payload)["file_id"], "sha256": batch.payload_hash,
        "reviewer": "fixture operator", "reason": "synthetic records",
        "reviewed_at": cleanup.now().isoformat(), "retain_until": cleanup.now().isoformat()}))
    with sqlite3.connect(manager.source) as db:
        db.execute("INSERT INTO commit_batches VALUES ('second','first','2026-12-09','COMMITTED')")
        batch.record(db, commit_id="second", schema_hash=first["schema_hash"])
    with pytest.raises(StorageError, match="STORAGE_BATCH_NOT_BACKED_UP"):
        cleanup.batch_payload_candidate(manager.source, manager.root, batch.batch_id, release_path)
    manager.run(date(2026, 12, 9))

    domain = tmp_path / "consumers"
    domain.mkdir()
    refs = cleanup.capture_reference_scope({key: domain for key in cleanup.REQUIRED_REFERENCE_DOMAINS},
        reviewer="fixture operator", scope_reason="no external consumers exist in the fixture")
    refs.update(complete=True, unresolved_dynamic_references=0, excluded_required_sources=0)
    state = tmp_path / "executor"
    cleanup.initialize_root(state, [manager.source])
    context = {"state_root": str(state), "protected_roots": [str(manager.source)],
               "active_task_markers": [str(tmp_path / "running.lock")]}

    def prepare():
        candidate = cleanup.batch_payload_candidate(manager.source, manager.root, batch.batch_id, release_path)
        return cleanup.prepare_plan([candidate], refs, context, observation_seconds=0)

    def execute(plan):
        approval = {**cleanup.approval_request(plan), "decision": "APPROVED", "approver": "fixture operator",
                    "authorization_source": "synthetic test only", "approved_at": cleanup.now().isoformat(),
                    "expires_at": (cleanup.now() + timedelta(minutes=5)).isoformat()}
        return cleanup.execute(plan, approval, approval_sha256=cleanup.digest(approval), enabled=True)

    plan = prepare()
    execute(plan)
    assert not payload.exists()
    execute(cleanup.transition_plan(plan, action="ROLLBACK"))
    assert payload.is_file()
    plan = prepare()
    execute(plan)
    observation = tmp_path / "observation.txt"
    observation.write_text("synthetic payload isolation verified")
    purge = cleanup.transition_plan(plan, action="PURGE", observation={
        "status": "PASS", "plan_sha256": plan["record_sha256"], "reviewed_at": cleanup.now().isoformat(),
        "references_or_recovery_problems": False, "reviewer": "fixture operator",
        "evidence_paths": [str(observation)]})
    manager.pending_path.write_text("{}")
    with pytest.raises(StorageError, match="STORAGE_BACKUP_PENDING_RECONCILIATION"):
        execute(purge)
    assert Path(plan["items"][0]["quarantine_path"]).is_file()
    manager.pending_path.unlink()
    assert execute(purge)["results"][0]["state"] == "PURGED"
    assert not payload.exists()
    assert {p.name for p in batch.directory.iterdir()} == {
        "batch_manifest.json", "qa_evidence.json", "source_manifest.json"}


def test_restore_rejects_verified_archive_if_bytes_change(manager, tmp_path):
    from action_tracker.operations.backup_restore import BackupRestoreManager

    current = manager.run(date(2026, 12, 8))
    archive = manager._paths(current["backup_id"])[1]
    with archive.open("r+b") as stream:
        stream.seek(-1, 2)
        previous = stream.read(1)
        stream.seek(-1, 2)
        stream.write(bytes([previous[0] ^ 1]))
    target = tmp_path / "restore"
    with pytest.raises(StorageError, match="BACKUP_VERIFICATION_FAILED"):
        BackupRestoreManager(manager, target).restore("candidate.sqlite3")
    assert not (target / "candidate.sqlite3").exists()


def test_backup_cli_archives_verifies_and_restores_only_configured_files(manager, tmp_path, capsys):
    from action_tracker.cli import main

    config_file = tmp_path / "isolated.json"
    config_file.write_text(json.dumps({
        "paths": {},
        "storage": {"mode": "SQLITE_PRIMARY", "db_path": str(manager.source)},
        "sqlite_backup_v1": {"enabled": True, "source_db": str(manager.source),
                             "archive_root": str(manager.root), "restore_root": str(tmp_path / "restore")},
    }), encoding="utf-8")
    args = ["backup", "--config", str(config_file)]
    assert main([*args, "run"]) == 0
    run = json.loads(capsys.readouterr().out)
    assert main([*args, "verify"]) == 0
    assert json.loads(capsys.readouterr().out)["backup_id"] == run["backup_id"]
    assert main([*args, "restore", "--name", "restored.sqlite3"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "BASELINE_RESTORED"
    assert Path(report["target"]) == tmp_path / "restore" / "restored.sqlite3"


def test_recovery_does_not_guess_whether_a_staged_batch_committed(manager, tmp_path):
    from action_tracker.operations.backup_restore import BackupRestoreManager
    from action_tracker.operations.batch_recovery import BatchRecovery
    from action_tracker.operations.batch_staging import BatchStagingManager

    manager.run(date(2026, 12, 8))
    staging = BatchStagingManager(manager.root / "batches")
    batch = staging.stage(batch_id="unconfirmed", source_type="DETAIL_CORRECTION",
                          base_commit_id="first", payload={"approved": "payload"},
                          qa_evidence={"qa": "PASS"}, source_manifest={"source": "fixture"})
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / "recovery"), staging)
    assert recovery.plan()["unconfirmed"] == [
        {"batch_id": batch.batch_id, "reason": "COMMIT_UNCONFIRMED"}
    ]
    with pytest.raises(StorageError, match="RECOVERY_UNCONFIRMED_BATCHES"):
        recovery.restore_and_replay("candidate.sqlite3")
    assert not (tmp_path / "recovery" / "candidate.sqlite3").exists()


def test_post_commit_receipt_failure_reconciles_from_live_ledger(manager, monkeypatch):
    from action_tracker.operations.batch_staging import (
        BatchStagingManager, PreparedBatch, commit_staged_transaction,
    )

    staging = BatchStagingManager(manager.root / "batches")
    batch = staging.stage(batch_id="committed", source_type="DETAIL_CORRECTION",
                          base_commit_id="first", payload={"approved": "payload"},
                          qa_evidence={"qa": "PASS"}, source_manifest={"source": "fixture"})

    def fail_receipt(self, db, *, commit_id):
        raise OSError("simulated E drive interruption")

    with monkeypatch.context() as patch:
        patch.setattr(PreparedBatch, "write_receipt", fail_receipt)
        with sqlite3.connect(manager.source) as db:
            db.execute("INSERT INTO commit_batches VALUES ('next','first','2026-12-09','COMMITTED')")
            commit_staged_transaction(db, batch, "next")
    assert batch.read_receipt() is None
    assert staging.reconcile_receipts(manager.source)["confirmed"] == [batch.batch_id]
    assert batch.read_receipt()["commit_id"] == "next"


@pytest.mark.parametrize("fault", ["permission", "write", "integrity", "manifest", "new-hash"])
def test_interrupted_publication_keeps_verified_snapshot(manager, monkeypatch, fault):
    previous = manager.run(date(2026, 12, 8))
    previous_id = previous["backup_id"]
    publish = backup_manager._publish_json
    inspect = manager.verifier.inspect
    copy = backup_manager.copy_database_pages
    verify = manager.verify

    def publish_with_failure(path, payload):
        if fault == "manifest" and path.name == f"{payload.get('backup_id')}.json":
            raise OSError("simulated manifest write failure")
        publish(path, payload)

    def inspect_with_failure(path, **kwargs):
        if fault == "integrity" and path.suffix == ".tmp":
            raise StorageError("BACKUP_INTEGRITY_FAILED")
        return inspect(path, **kwargs)

    def copy_with_failure(source, destination, **kwargs):
        if fault == "permission":
            raise PermissionError("simulated archive permission refusal")
        if fault == "write":
            destination.write_bytes(b"partial")
            raise OSError("simulated archive write failure")
        copy(source, destination, **kwargs)

    def verify_with_failure(backup_id):
        if fault == "new-hash" and backup_id != previous_id:
            candidate = manager._paths(backup_id)[1]
            with candidate.open("r+b") as stream:
                stream.seek(-1, 2)
                old = stream.read(1)
                stream.seek(-1, 2)
                stream.write(bytes([old[0] ^ 1]))
        return verify(backup_id)

    with monkeypatch.context() as patch:
        patch.setattr(backup_manager, "_publish_json", publish_with_failure)
        patch.setattr(manager.verifier, "inspect", inspect_with_failure)
        patch.setattr(backup_manager, "copy_database_pages", copy_with_failure)
        patch.setattr(manager, "verify", verify_with_failure)
        with pytest.raises((StorageError, OSError)):
            manager.run(date(2026, 12, 9))

    assert manager._current() == [previous_id]
    assert manager.verify(previous_id) == previous
    assert manager.run(date(2026, 12, 9))["backup_id"] != previous_id


def test_process_exit_during_copy_recovers_without_replacing_previous(manager):
    import subprocess
    import sys

    previous = manager.run(date(2026, 12, 8))
    script = """
import os
import sys
from datetime import date
from pathlib import Path
from action_tracker.operations import backup_manager

def copy_then_crash(source, dest, **kwargs):
    with dest.open("wb") as stream:
        stream.write(b"partial sqlite image")
        stream.flush()
        os.fsync(stream.fileno())
    os._exit(82)

backup_manager.copy_database_pages = copy_then_crash
backup_manager.BackupManager(Path(sys.argv[1]), Path(sys.argv[2])).run(date(2026, 12, 9))
"""
    result = subprocess.run([sys.executable, "-c", script, str(manager.source), str(manager.root)],
                            check=False, capture_output=True, timeout=60)
    assert result.returncode == 82, result.stderr
    assert manager.pending_path.is_file()
    assert manager._current() == [previous["backup_id"]]
    assert manager.verify(previous["backup_id"]) == previous
    next_receipt = manager.run(date(2026, 12, 9))
    assert next_receipt["backup_id"] != previous["backup_id"]
    assert not manager.pending_path.exists()


def test_concurrent_backup_requests_share_one_daily_snapshot(manager, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    original = backup_manager.copy_database_pages
    copy_started, allow_copy = Event(), Event()

    def controlled_copy(source, destination, **kwargs):
        copy_started.set()
        if not allow_copy.wait(timeout=20):
            raise TimeoutError("backup test did not release copy barrier")
        return original(source, destination, **kwargs)

    monkeypatch.setattr(backup_manager, "copy_database_pages", controlled_copy)
    today = date(2026, 12, 8)
    with ThreadPoolExecutor(max_workers=2) as threads:
        first = threads.submit(manager.run, today)
        try:
            assert copy_started.wait(timeout=20)
            concurrent = threads.submit(manager.run, today)
            with pytest.raises(StorageError, match="BACKUP_ALREADY_RUNNING"):
                concurrent.result(timeout=20)
        finally:
            allow_copy.set()
        committed = first.result(timeout=20)
    retry = manager.run(today)
    assert retry["backup_id"] == committed["backup_id"]
    assert len(list((manager.root / "backups").glob("*.sqlite3"))) == 1


def test_staging_capacity_blocks_new_batch_without_discarding_existing_input(tmp_path):
    from action_tracker.operations.batch_staging import BatchStagingManager

    root = tmp_path / "archive"
    payload = {"payload": "test" * 100}
    evidence = {"qa": "PASS"}
    source = {"source": "fixture"}
    staging = BatchStagingManager(root)
    before = staging.stage(batch_id="existing", source_type="DETAIL_CORRECTION", base_commit_id="head",
                           payload=payload, qa_evidence=evidence, source_manifest=source)
    capped = BatchStagingManager(root, max_bytes=staging.disk_usage())
    with pytest.raises(StorageError, match="STORAGE_STAGE_BUDGET_EXCEEDED"):
        capped.stage(batch_id="new", source_type="DETAIL_CORRECTION", base_commit_id="head",
                     payload=payload, qa_evidence=evidence, source_manifest=source)
    assert capped.read("existing") == before
    assert [batch.batch_id for batch in capped.inventory()] == ["existing"]
    assert list(root.glob(".stage-*")) == []


def test_scheduler_keeps_failure_diagnostic_on_independent_state_path(manager, tmp_path, monkeypatch):
    from action_tracker.operations.backup_run_status import BackupRunStatus

    diagnostics = BackupRunStatus(tmp_path / "primary-state")
    previous = diagnostics.run(manager, date(2026, 12, 8), force_reason=None)

    def unavailable(*args, **kwargs):
        raise PermissionError("archive unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(manager, "run", unavailable)
        with pytest.raises(PermissionError, match="archive unavailable"):
            diagnostics.run(manager, date(2026, 12, 9), force_reason=None)
    evidence = diagnostics.latest()
    assert evidence["last_success"]["backup_id"] == previous["backup_id"]
    assert evidence["last_failure"]["status"] == "PERMISSION_BLOCKED"
    assert manager.verify(previous["backup_id"]) == previous
