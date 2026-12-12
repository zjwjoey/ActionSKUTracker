"""CI_SAFE: exact daily post-commit Registry reconciliation on fixture databases."""
from datetime import date

import pytest

from action_tracker.database.connection import connect
from action_tracker.database.integration import commit_daily_bundle
from action_tracker.database.storage_ledger import initialize_storage_ledger
from action_tracker.localization.registry.repository import LocalizationRegistry
from action_tracker.operations import registry
from action_tracker.operations.backup_manager import BackupManager
from action_tracker.operations.batch_staging import BatchStagingManager, managed_recovery_receipt
from action_tracker.operations.registry_state_fingerprint import registry_state_fingerprint
from action_tracker.operations.storage_foundation import StorageError
import test_positive_fact_consumers as partial_fixture
from test_database_integration import _bundle, _cfg


def enable_exact(cfg, day):
    path = cfg["storage"]["db_path"]
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        initialize_storage_ledger(db)
    archive = cfg["project_root"] / "archive"
    BackupManager(path, archive, reserve_bytes=0).run(day)
    cfg["sqlite_backup_v1"] = {"enabled": True, "source_db": str(path),
        "archive_root": str(archive), "exact_daily_replay": True}
    return BatchStagingManager(archive / "batches")


def test_exact_retry_repairs_missing_receipt_without_registry_write(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, mode="SQLITE_PRIMARY")
    path = cfg["storage"]["db_path"]
    commit_daily_bundle(cfg, _bundle(cfg, run_id="baseline"))
    staging = enable_exact(cfg, date(2026, 8, 30))
    run_id = "exact-retry"
    commit = commit_daily_bundle(cfg, _bundle(cfg, run_id=run_id))
    batch = staging.read(run_id)
    original_receipt = batch.read_receipt()
    (batch.directory / "committed.json").rename(batch.directory / "fixture-original-receipt.json")
    with connect(path) as db:
        before = registry_state_fingerprint(db)
    args = {"source_run_id": run_id, "fact_commit_id": commit, "business_date": "2026-08-30"}
    registry.record_registry_status(cfg, **args, result={"status": "PENDING"})

    def forbidden(*args, **kwargs):
        raise AssertionError("retry re-ingested source")

    monkeypatch.setattr(LocalizationRegistry, "ingest_records", forbidden)
    assert registry.retry_registry(cfg, **args)["atomic_registry_commit"]
    assert batch.read_receipt() == original_receipt
    assert registry.retry_registry(cfg, **args)["recovery_result"] == "ALREADY_READY"
    with connect(path) as db:
        assert registry_state_fingerprint(db) == before


def test_exact_partial_daily_ingests_only_inside_fact_transaction(tmp_path, monkeypatch):
    commit = partial_fixture._commit_phase
    def exact_commit(cfg, **kwargs):
        enable_exact(cfg, date(2026, 10, 30))
        return commit(cfg, **kwargs)
    monkeypatch.setattr(partial_fixture, "_commit_phase", exact_commit)
    ingest = LocalizationRegistry.ingest_records
    calls = []
    def verify(self, *args, **kwargs):
        assert kwargs.get("transaction") is not None
        calls.append(kwargs.get("source_run_id"))
        return ingest(self, *args, **kwargs)
    monkeypatch.setattr(LocalizationRegistry, "ingest_records", verify)
    cfg, _, report, _, _ = partial_fixture._partial(tmp_path, monkeypatch)
    assert calls == ["partial"]
    assert report["translation_registry"]["atomic_registry_commit"] is True
    with connect(cfg["storage"]["db_path"]) as db:
        assert [row[0] for row in db.execute("SELECT requested_fields FROM translation_queue")] == ["spec"]



def test_migrated_primary_cannot_fall_back_to_legacy_full_copy(tmp_path):
    cfg = _cfg(tmp_path, mode="SQLITE_PRIMARY")
    path = cfg["storage"]["db_path"]
    commit_daily_bundle(cfg, _bundle(cfg, run_id="legacy"))
    assert managed_recovery_receipt(cfg, path) is None
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        initialize_storage_ledger(db)
    with pytest.raises(StorageError, match="STORAGE_V1_STAGING_REQUIRED"):
        managed_recovery_receipt(cfg, path)
    cfg["sqlite_backup_v1"] = {"enabled": False, "exact_daily_replay": True}
    with pytest.raises(StorageError, match="EXACT_DAILY_REPLAY_REQUIRES_MANAGED_BACKUP"):
        managed_recovery_receipt(cfg, path)
