import sqlite3
from pathlib import Path

import pytest

from action_tracker.database.connection import connect
from action_tracker.database.immutable_patches import (
    append_patch_event,
    create_localization_patch,
    validate_patch_apply,
)
from action_tracker.database.production import ProductionDatabaseError, apply_approved_localization_patches
from action_tracker.database.provenance import sync_localization_field_provenance
from action_tracker.database.schema import migrate_v2
from action_tracker.services.hashing import localization_source_hash


FIELDS = ("name", "cat1", "cat2", "spec", "description", "details")


def _primary(tmp_path: Path) -> Path:
    path = tmp_path / "primary.sqlite"
    migrate_v2(path, role="PRIMARY")
    source_hash = localization_source_hash({"name_es": "Producto", "cat1_es": "Hogar", "cat2_es": "Almacenamiento", "spec_es": "2 unidades", "desc_es": "Descripción", "details_es": "Detalles"})
    with connect(path) as db:
        db.execute("INSERT INTO products(canonical_id,official_sku,status) VALUES('c1','1001','CURRENT')")
        db.execute("INSERT INTO product_localizations(official_sku,language,name,cat1,cat2,spec,description,details,updated_at,source_hash) VALUES(?,?,?,?,?,?,?,?,?,?)", ('1001','es','Producto','Hogar','Almacenamiento','2 unidades','Descripción','Detalles','now',source_hash))
        db.execute("INSERT INTO product_localizations(official_sku,language,name,cat1,cat2,spec,description,details,updated_at,source_hash) VALUES(?,?,?,?,?,?,?,?,?,?)", ('1001','zh','旧名','家居','收纳','2件','旧描述','旧详情','now',source_hash))
        db.execute("INSERT INTO runs(run_id,run_date,status,qa_state,dry_run,started_at,ended_at,schema_version) VALUES('r1','2026-09-08','COMMITTED','PASS',0,'2026-09-08T00:00:00+00:00','2026-09-08T00:00:00+00:00','2.0.0')")
        db.execute("INSERT INTO commit_batches(commit_id,run_id,bundle_hash,schema_version,started_at,committed_at,status) VALUES('C1','r1','h','2.0.0','2026-09-08T00:00:00+00:00','2026-09-08T00:00:00+00:00','COMMITTED')")
        for field, value, status, freshness in (
            ("name", "旧名", "VERIFIED", "CURRENT"), ("cat1", "家居", "VERIFIED", "CURRENT"),
            ("cat2", "收纳", "PENDING", "STALE"), ("spec", "2件", "VERIFIED", "CURRENT"),
            ("description", "旧描述", "PENDING", "STALE"), ("details", "旧详情", "VERIFIED", "CURRENT"),
        ):
            sync_localization_field_provenance(db, {"official_sku": "1001", "language": "zh", field: value,
                f"{field}_source": "SEED", f"{field}_review_status": status,
                f"{field}_freshness_status": freshness, f"{field}_source_hash": source_hash,
                f"{field}_approved_by": "seed", f"{field}_approved_at": "now", f"{field}_applied_commit_id": "C1"}, commit_id="C1", now="now")
    return path


def _patch(path: Path, patch_id: str, field: str, old: str, new: str, base: str = "C1"):
    with connect(path) as db:
        source_hash = db.execute("SELECT source_hash FROM product_localizations WHERE official_sku='1001' AND language='es'").fetchone()[0]
    create_localization_patch(path, patch_id=patch_id, official_sku="1001", language="zh", field_name=field,
                              old_value=old, new_value=new, source_hash=source_hash, source_allowlist=["MANUAL"], created_by="human",
                              evidence={"field_name": field, "base_commit_id": base})
    append_patch_event(path, patch_id=patch_id, event_type="PATCH_APPROVED", actor="human:reviewer",
                       evidence={"field_name": field, "base_commit_id": base, "source_name": "MANUAL"})


def test_partial_apply_preserves_other_field_state_and_hash(tmp_path):
    path = _primary(tmp_path)
    _patch(path, "p-desc", "description", "旧描述", "新描述")
    result = apply_approved_localization_patches(path, patch_ids=["p-desc"], expected_base_commit_id="C1", actor="human")
    assert result["applied_fields"] == 1
    with connect(path) as db:
        rows = {row[0]: tuple(row[1:]) for row in db.execute("SELECT field_name,value,review_status,freshness_status,source_hash FROM localization_fields WHERE official_sku='1001' AND language='zh'")}
        assert rows["description"][0] == "新描述"
        assert rows["description"][1:3] == ("APPROVED", "CURRENT")
        assert rows["cat2"] == ("收纳", "PENDING", "STALE", rows["cat2"][3])
        assert rows["details"] == ("旧详情", "VERIFIED", "CURRENT", rows["details"][3])


def test_stale_bundle_and_old_value_are_rejected(tmp_path):
    path = _primary(tmp_path)
    _patch(path, "p1", "description", "旧描述", "新描述")
    _patch(path, "p2", "name", "旧名", "新名")
    apply_approved_localization_patches(path, patch_ids=["p2"], expected_base_commit_id="C1", actor="human")
    with pytest.raises(ProductionDatabaseError, match="STALE_LOCALIZATION_APPLY_BUNDLE"):
        apply_approved_localization_patches(path, patch_ids=["p1"], expected_base_commit_id="C1", actor="human")
    with connect(path) as db:
        assert db.execute("SELECT name FROM product_localizations WHERE official_sku='1001' AND language='zh'").fetchone()[0] == "新名"


def test_active_primary_patch_schema_adapter_supports_full_lifecycle(tmp_path):
    path = tmp_path / "active.sqlite"
    migrate_v2(path, role="PRIMARY")
    with connect(path) as db:
        db.execute("INSERT INTO products(canonical_id,official_sku,status) VALUES('c1','1001','CURRENT')")
        db.execute("DROP TABLE localization_patch_events")
        db.execute("DROP TABLE localization_patches")
        db.executescript("""
            CREATE TABLE localization_patches (
              patch_id TEXT PRIMARY KEY, parent_patch_id TEXT, official_sku TEXT NOT NULL,
              language TEXT NOT NULL, field_name TEXT NOT NULL, old_value TEXT, new_value TEXT,
              source_hash TEXT NOT NULL, reason TEXT NOT NULL, created_by TEXT NOT NULL,
              created_at TEXT NOT NULL, revision INTEGER NOT NULL
            );
            CREATE TABLE localization_patch_events (
              event_id TEXT PRIMARY KEY, patch_id TEXT NOT NULL, event_type TEXT NOT NULL,
              actor TEXT NOT NULL, reason TEXT, event_json TEXT NOT NULL, occurred_at TEXT NOT NULL
            );
        """)
    create_localization_patch(path, patch_id="active-p1", official_sku="1001", language="zh", field_name="name",
                              old_value="旧", new_value="新", source_hash="h", created_by="human", reason="review")
    append_patch_event(path, patch_id="active-p1", event_type="PATCH_APPROVED", actor="human:reviewer", evidence={"field_name": "name", "source_name": "MANUAL"})
    assert validate_patch_apply(path, patch_id="active-p1", current_source_hash="h", source_name="MANUAL")["status"] == "APPROVED"
    append_patch_event(path, patch_id="active-p1", event_type="PATCH_APPLIED", actor="system", evidence={"commit_id": "C1"})
    append_patch_event(path, patch_id="active-p1", event_type="PATCH_REVOKED", actor="human", evidence={"reason": "correction", "superseding_patch_id": "active-p2"})
    with connect(path) as db:
        assert [row[0] for row in db.execute("SELECT event_type FROM localization_patch_events WHERE patch_id='active-p1' ORDER BY occurred_at")] == ["PATCH_CREATED", "PATCH_APPROVED", "PATCH_APPLIED", "PATCH_REVOKED"]


def test_managed_patch_apply_keeps_approval_and_ledger_in_step(tmp_path):
    from datetime import date
    from action_tracker.database.storage_ledger import initialize_storage_ledger
    from action_tracker.operations.backup_manager import BackupManager
    from action_tracker.operations.backup_restore import BackupRestoreManager
    from action_tracker.operations.batch_recovery import BatchRecovery
    from action_tracker.operations.batch_staging import BatchStagingManager

    path = _primary(tmp_path)
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        initialize_storage_ledger(db)
    manager = BackupManager(path, tmp_path / "archive", reserve_bytes=0)
    manager.run(date(2026, 12, 8))
    staging = BatchStagingManager(manager.root / "batches")
    _patch(path, "managed-desc", "description", "旧描述", "新描述")
    result = apply_approved_localization_patches(
        path, patch_ids=["managed-desc"], expected_base_commit_id="C1", actor="human",
        run_id="managed-apply", staging=staging,
    )
    prepared = staging.read("managed-apply")
    with connect(path) as db:
        row = db.execute("SELECT commit_id,payload_hash FROM storage_commit_ledger").fetchone()
        assert tuple(row) == (result["commit_id"], prepared.payload_hash)
        assert db.execute("SELECT description FROM product_localizations WHERE language='zh'").fetchone()[0] == "新描述"
    path.rename(path.with_suffix(".offline"))
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / "recovery"), staging)
    report = recovery.restore_and_replay("chinese-recovered.sqlite3")
    assert report["latest_commit_id"] == result["commit_id"]
    with connect(Path(report["target"])) as db:
        assert db.execute("SELECT description FROM product_localizations WHERE language='zh'").fetchone()[0] == "新描述"


def test_twenty_business_tasks_share_daily_backup_and_replay_in_order(tmp_path):
    from datetime import date

    from action_tracker.data_quality.collection import evaluate_and_persist
    from action_tracker.database.integration import commit_daily_bundle
    from action_tracker.database.production import CommitBundle, apply_detail_corrections
    from action_tracker.database.storage_ledger import initialize_storage_ledger
    from action_tracker.operations.backup_manager import BackupManager
    from action_tracker.operations.backup_restore import BackupRestoreManager
    from action_tracker.operations.batch_recovery import BatchRecovery
    from action_tracker.operations.batch_staging import BatchStagingManager
    from action_tracker.operations.storage_foundation import StorageError

    path = _primary(tmp_path)
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        initialize_storage_ledger(db)
    manager = BackupManager(path, tmp_path / "archive", reserve_bytes=0)
    baseline = manager.run(date(2026, 12, 8))
    staging = BatchStagingManager(manager.root / "batches")
    cfg = {"storage": {"mode": "SQLITE_PRIMARY", "db_path": path},
           "sqlite_backup_v1": {"enabled": True, "source_db": path, "archive_root": manager.root}}
    head = "C1"
    for kind, field, initial, count in (("repair", "description", "旧描述", 6),
                                        ("apply", "name", "旧名", 5)):
        value = initial
        for i in range(count):
            batch_id = f"{kind}-{i}"
            target_value = f"{field} {i}"
            patch_id = f"patch-{batch_id}"
            _patch(path, patch_id, field, value, target_value, base=head)
            result = apply_approved_localization_patches(
                path, patch_ids=[patch_id], expected_base_commit_id=head, actor="human",
                run_id=batch_id, staging=staging,
            )
            head, value = result["commit_id"], target_value

    for i in range(5):
        run_id = f"daily-{i}"
        run_date = f"2026-12-{i + 1:02d}"
        report = {"run_date": run_date, "qa_state": "PASS", "sitemap_unique": 100,
                  "listing_unique": 100, "current_valid": 100, "price_coverage": 1.0,
                  "cat2_coverage": 1.0, "description_coverage": 1.0, "detail_failure_rate": 0.0,
                  "category_coverage": {f"cat-{j}": True for j in range(15)}}
        quality = evaluate_and_persist(path, run_id, report)
        bundle = CommitBundle(run_id=run_id, observation_date=run_date, qa_state="PASS",
                              run_record={**report, "collection_metrics_hash": quality.metrics_hash},
                              base_commit_id=head, collection_quality_state=quality.state,
                              requires_collection_integrity=True)
        head = commit_daily_bundle(cfg, bundle)
        assert commit_daily_bundle(cfg, bundle) == head

    for i in range(4):
        detail = apply_detail_corrections(
            path, parent_run_id=run_id, details_by_sku={"1001": {"spec_es": f"{20 + i} cm"}},
            mode="APPLY", staging=staging,
        )
        head, run_id = detail["commit_id"], detail["correction_run_id"]

    batches = list(staging.inventory())
    assert len(batches) == 20
    assert len(list((manager.root / "backups").glob("*.sqlite3"))) == 1
    assert manager.run(date(2026, 12, 8))["backup_id"] == baseline["backup_id"]
    assert {batch.read_receipt()["commit_sequence"] for batch in batches} == set(range(1, 21))
    with pytest.raises(StorageError, match="STORAGE_BATCH_PAYLOAD_CONFLICT"):
        staging.stage(batch_id="repair-0", source_type="LOCALIZATION_PATCH_APPLY", base_commit_id="C1",
                      payload={"changed": True}, qa_evidence={"state": "PASS"},
                      source_manifest={"source": "different"})

    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / "isolated"), staging)
    result = recovery.restore_and_replay("twenty-batches.sqlite3")
    assert result["latest_commit_id"] == head
    assert len(result["applied_batches"]) == 20
    assert result["commit_sequence"] == 20
    with connect(Path(result["target"])) as db:
        assert db.execute("SELECT spec FROM product_localizations WHERE language='es'").fetchone()[0] == "23 cm"
        assert db.execute("SELECT name FROM product_localizations WHERE language='zh'").fetchone()[0] == "name 4"
    current = manager.run(date(2026, 12, 9))
    assert set(current["covered_batches"]) == {batch.batch_id for batch in batches}
    assert len(list((manager.root / "backups").glob("*.sqlite3"))) == 1
