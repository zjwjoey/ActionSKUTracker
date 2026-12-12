"""CI_SAFE: QA-checked daily facts and their registry commit atomically."""
from dataclasses import replace
from datetime import date
from pathlib import Path
import shutil
import sqlite3

import pytest

from action_tracker.database.connection import connect
from action_tracker.database.integration import acknowledge_compatibility_exports, commit_daily_bundle
from action_tracker.database.production import ProductionWriter, apply_approved_localization_patches, apply_detail_corrections, mark_export_sync
from action_tracker.database.storage_ledger import initialize_storage_ledger
from action_tracker.localization.registry.repository import LocalizationRegistry
from action_tracker.operations.batch_staging import BatchStagingManager
from action_tracker.operations.batch_recovery import BatchRecovery
from action_tracker.operations.backup_manager import BackupManager
from action_tracker.operations.backup_restore import BackupRestoreManager
from action_tracker.operations.projection_batch_evidence import ProjectionBatchEvidence
from action_tracker.operations.projection_companion import ProjectionCompanion
from action_tracker.operations.storage_foundation import StorageError
from test_database_integration import _bundle, _cfg


def test_daily_fact_and_registry_share_transaction_and_rollback(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, mode="SQLITE_PRIMARY")
    path = cfg["storage"]["db_path"]
    baseline = commit_daily_bundle(cfg, _bundle(cfg, run_id="baseline"))
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        initialize_storage_ledger(db)
    staging = BatchStagingManager(tmp_path / "batch-stage")
    writer = ProductionWriter(path, role="PRIMARY", staging=staging, atomic_registry=True)
    first = replace(_bundle(cfg, run_id="atomic-first"), base_commit_id=baseline)
    head = writer.commit(first)
    with connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM translation_source_versions WHERE source_run_id='atomic-first'").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM translation_queue WHERE run_id='atomic-first'").fetchone()[0] > 0
        assert db.execute("SELECT COUNT(*) FROM storage_commit_ledger WHERE commit_id=?", (head,)).fetchone()[0] == 1
    failed = replace(_bundle(cfg, run_id="atomic-failed"), base_commit_id=head)
    def fail_after_ingest(self, *args, **kwargs):
        original(self, *args, **kwargs)
        kwargs['transaction'].execute("INSERT INTO translation_queue(queue_id,official_sku,language,source_hash,requested_fields,reason,priority,status,run_id,created_at) VALUES('injected','1001','zh','x','name','TEST','NORMAL','PENDING','atomic-failed','2026-12-11')")
        raise RuntimeError("injected after registry writes")
    original = LocalizationRegistry.ingest_records
    monkeypatch.setattr(LocalizationRegistry, "ingest_records", fail_after_ingest)
    with pytest.raises(RuntimeError, match="injected"):
        writer.commit(failed)
    with connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM commit_batches WHERE run_id='atomic-failed'").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM storage_commit_ledger WHERE batch_id='atomic-failed'").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM translation_source_versions WHERE source_run_id='atomic-failed'").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM translation_queue WHERE queue_id='injected'").fetchone()[0] == 0
    assert staging.read("atomic-failed").read_receipt() is None


def test_isolated_daily_replay_preserves_registry_rows(tmp_path):
    cfg = _cfg(tmp_path, mode="SQLITE_PRIMARY")
    path = cfg["storage"]["db_path"]
    baseline = commit_daily_bundle(cfg, _bundle(cfg, run_id="baseline"))
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        initialize_storage_ledger(db)
    registry = LocalizationRegistry(path, role="PRIMARY")
    registry.ingest_records([{"sku": "1001", "name_es": "Producto", "spec_es": "99 ml"}],
                            source_run_id="prior", observed_at="2026-08-29")
    with connect(path) as db:
        unit = db.execute("SELECT unit_id FROM translation_units WHERE field_name='name_es'").fetchone()[0]
    parent = registry.record_revision(unit_id=unit, target_text="商品", provider="fixture", model="fixture",
        request_hash="r", response_hash="s", qa_status="PASS", review_status="HUMAN_REVIEWED")
    assert registry.approve_revision(parent, actor="human:fixture")
    registry.close()
    restored = tmp_path / "restored.sqlite3"
    with sqlite3.connect(path) as source, sqlite3.connect(restored) as target:
        source.backup(target)
    staging = BatchStagingManager(tmp_path / "production-stage")
    writer = ProductionWriter(path, role="PRIMARY", staging=staging, atomic_registry=True)
    bundle = replace(_bundle(cfg, run_id="daily-next"), base_commit_id=baseline)
    head = writer.commit(bundle)
    with connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM translation_revisions WHERE parent_revision_id=?", (parent,)).fetchone()[0] == 1
    original = staging.read("daily-next")
    receipt = original.read_receipt()
    local = BatchStagingManager(tmp_path / "replay-stage")
    local.root.mkdir()
    shutil.copytree(original.directory, local._directory("daily-next"))
    BatchRecovery._replay_batch(restored, local, local._directory("daily-next"), receipt)
    tables = ("products", "product_detail_state", "reviews", "sync_queue", "translation_source_versions",
              "translation_units", "translation_revisions", "translation_revision_events", "translation_queue")
    with sqlite3.connect(path) as original_db, sqlite3.connect(restored) as replayed:
        for table in tables:
            assert original_db.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall() == replayed.execute(
                f"SELECT * FROM {table} ORDER BY 1").fetchall(), table
        assert replayed.execute("SELECT commit_id FROM commit_batches WHERE run_id='daily-next'").fetchone()[0] == head
        names = [r[0] for r in original_db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        differences = []
        for table in names:
            quoted = '"' + table.replace('"', '""') + '"'
            left = sorted(map(repr, original_db.execute(f"SELECT * FROM {quoted}").fetchall()))
            right = sorted(map(repr, replayed.execute(f"SELECT * FROM {quoted}").fetchall()))
            if left != right:
                differences.append(table)
        assert not differences, f"isolated replay differs in persistent tables: {differences}"
    projections = [tmp_path / name for name in ("master.xlsx", "known.csv", "offline.csv")]
    for item in projections:
        item.write_bytes(item.name.encode())
    mark_export_sync(path, head, master=projections[0], known=projections[1], offline=projections[2])
    with sqlite3.connect(path) as original_db, sqlite3.connect(restored) as replayed:
        original_sync = original_db.execute("SELECT * FROM export_sync WHERE commit_id=?", (head,)).fetchone()
        replayed_sync = replayed.execute("SELECT * FROM export_sync WHERE commit_id=?", (head,)).fetchone()
        assert original_sync != replayed_sync  # projection acknowledgment occurs after the fact commit
    evidence = ProjectionBatchEvidence(tmp_path / "projection-evidence")
    captured = evidence.capture(path, original, dict(zip(("master", "known", "offline"), projections)))
    assert captured["receipt"] == receipt
    assert captured["export_sync"]["commit_id"] == head
    assert evidence.verify(original) == captured
    mark_export_sync(path, head, master=projections[0], known=projections[1], offline=projections[2])
    assert evidence.capture(path, original, dict(zip(("master", "known", "offline"), projections))) == captured
    with pytest.raises(StorageError, match="PROJECTION_RESTORE_TARGET_UNSAFE"):
        evidence.restore_isolated(original, target=path, primary=path, restore_root=tmp_path)
    wrong = tmp_path / "wrong-identity.sqlite3"
    with sqlite3.connect(restored) as source, sqlite3.connect(wrong) as destination:
        source.backup(destination)
    with sqlite3.connect(wrong) as db:
        db.execute("UPDATE schema_metadata SET value='wrong-database' WHERE key='database_id'")
    with pytest.raises(StorageError, match="PROJECTION_RESTORE_IDENTITY_MISMATCH"):
        evidence.restore_isolated(original, target=wrong, primary=path, restore_root=tmp_path)
    assert not list(tmp_path.glob("wrong-identity.original-projections-*"))
    report = evidence.restore_isolated(original, target=restored, primary=path, restore_root=tmp_path)
    assert report["status"] == "ISOLATED_PROJECTION_EVIDENCE_RESTORED"
    with sqlite3.connect(path) as original_db, sqlite3.connect(restored) as replayed:
        for table in names:
            quoted = '"' + table.replace('"', '""') + '"'
            assert sorted(map(repr, original_db.execute(f"SELECT * FROM {quoted}").fetchall())) == sorted(
                map(repr, replayed.execute(f"SELECT * FROM {quoted}").fetchall())), table
    stored_master = evidence._directory("daily-next") / captured["files"]["master"]["name"]
    stored_master.write_bytes(b"corrupted")
    with pytest.raises(StorageError, match="PROJECTION_BATCH_EVIDENCE_INVALID"):
        evidence.verify(original)


def test_daily_entry_captures_projection_evidence_and_retries_after_failure(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, mode="SQLITE_PRIMARY")
    path = cfg["storage"]["db_path"]
    baseline = commit_daily_bundle(cfg, _bundle(cfg, run_id="baseline"))
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        initialize_storage_ledger(db)
    BackupManager(path, tmp_path / 'archive', reserve_bytes=0).run(date(2026, 8, 30))
    cfg["sqlite_backup_v1"] = {"enabled": True, "source_db": str(path),
        "archive_root": str(tmp_path / "archive"), "exact_daily_replay": True}
    head = commit_daily_bundle(cfg, replace(_bundle(cfg, run_id="daily-entry"), base_commit_id=baseline))
    for file in (cfg["paths"]["master"], cfg["paths"]["state"] / "known_skus.csv",
                 cfg["paths"]["state"] / "offline_skus.csv"):
        file.write_bytes(file.name.encode())
    original_capture = ProjectionBatchEvidence.capture
    def interrupted(*args, **kwargs):
        raise OSError("injected capture interruption")
    monkeypatch.setattr(ProjectionBatchEvidence, "capture", interrupted)
    with pytest.raises(OSError, match="injected"):
        acknowledge_compatibility_exports(cfg, head)
    with connect(path) as db:
        before = dict(db.execute("SELECT * FROM export_sync WHERE commit_id=?", (head,)).fetchone())
    monkeypatch.setattr(ProjectionBatchEvidence, "capture", original_capture)
    result = acknowledge_compatibility_exports(cfg, head)
    assert result["projection_batch_id"] == "daily-entry"
    assert acknowledge_compatibility_exports(cfg, head)["projection_batch_id"] == "daily-entry"
    with connect(path) as db:
        assert dict(db.execute("SELECT * FROM export_sync WHERE commit_id=?", (head,)).fetchone()) == before


def test_configured_cli_recovery_requires_evidence_and_restores_full_candidate(tmp_path, monkeypatch):
    from argparse import Namespace
    from action_tracker.operations import sqlite_backup_cli
    from action_tracker.operations.registry import committed_registry_records
    from action_tracker.operations.registry_approval_batch import run_configured_ingest_task

    cfg = _cfg(tmp_path, mode="SQLITE_PRIMARY")
    path = cfg["storage"]["db_path"]
    baseline = commit_daily_bundle(cfg, _bundle(cfg, run_id="baseline"))
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        initialize_storage_ledger(db)
    archive = tmp_path / "archive"
    manager = BackupManager(path, archive, reserve_bytes=0)
    projections = {"master": cfg["paths"]["master"], "known": cfg["paths"]["state"] / "known_skus.csv",
                   "offline": cfg["paths"]["state"] / "offline_skus.csv"}
    for file in projections.values():
        file.write_bytes(file.name.encode())
    mark_export_sync(path, baseline, **projections)
    backup = manager.run(date(2026, 8, 30))
    ProjectionCompanion(path, archive, projections)(backup)
    cfg["sqlite_backup_v1"] = {"enabled": True, "source_db": str(path),
        "archive_root": str(archive), "restore_root": str(tmp_path / "restore"),
        "exact_daily_replay": True, "preserve_projection_materials": True}
    head = commit_daily_bundle(cfg, replace(_bundle(cfg, run_id="daily-entry"), base_commit_id=baseline))
    staging = BatchStagingManager(archive / "batches")
    plan_args = Namespace(config=None, backup_id=None, backup_action="recovery-plan")
    monkeypatch.setattr(sqlite_backup_cli, "load_settings", lambda **kwargs: cfg)
    assert sqlite_backup_cli.run_command(plan_args)["status"] == "REVIEW_REQUIRED"
    for file in (cfg["paths"]["master"], cfg["paths"]["state"] / "known_skus.csv",
                 cfg["paths"]["state"] / "offline_skus.csv"):
        file.write_bytes(file.name.encode())
    acknowledge_compatibility_exports(cfg, head)
    source_run = "daily-entry"
    day = "2026-08-30"
    records = committed_registry_records(cfg, source_run_id=source_run, fact_commit_id=head, business_date=day)
    request = {"source_ready": True, "source_commit_id": head, "fact_commit_id": head,
               "source_run_id": source_run, "observed_at": day, "records": records}
    ingest = run_configured_ingest_task(cfg, path, "workflow-ingest-after-daily", request)
    assert ingest["status"] == "COMMITTED"
    cfg["sqlite_backup_v1"]["exact_daily_replay"] = False
    assert sqlite_backup_cli.run_command(plan_args)["status"] == "REVIEW_REQUIRED"
    cfg["sqlite_backup_v1"]["exact_daily_replay"] = True
    assert sqlite_backup_cli.run_command(plan_args)["status"] == "READY"
    restore_args = Namespace(config=None, backup_id=None, backup_action="restore-replay", name="candidate.sqlite3")
    result = sqlite_backup_cli.run_command(restore_args)
    assert result["projection_companion_scope"] == "BASELINE_ONLY_REVIEW_AFTER_REPLAY"
    assert result["projection_companion"]["commit_id"] == baseline
    assert result["approval_tasks"] == ["workflow-ingest-after-daily"]
    assert result["latest_commit_id"] == head
    assert result["projections"]["status"] == "ISOLATED_PROJECTION_EVIDENCE_RESTORED"
    with sqlite3.connect(path) as source, sqlite3.connect(result["target"]) as candidate:
        tables = [r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        for table in tables:
            quoted = '"' + table.replace('"', '""') + '"'
            assert sorted(map(repr, source.execute(f"SELECT * FROM {quoted}").fetchall())) == sorted(
                map(repr, candidate.execute(f"SELECT * FROM {quoted}").fetchall())), table
    evidence = ProjectionBatchEvidence(archive / "projection_batches")
    with pytest.raises(StorageError, match="STORAGE_BATCH_NOT_BACKED_UP"):
        evidence.release_covered(manager, staging, "daily-entry")
    assert evidence.verify(staging.read("daily-entry"))["receipt"]["commit_id"] == head
    files = {"master": cfg["paths"]["master"], "known": cfg["paths"]["state"] / "known_skus.csv",
             "offline": cfg["paths"]["state"] / "offline_skus.csv"}
    manager.run(date(2026, 8, 31))
    with pytest.raises(StorageError, match="PROJECTION_COMPANION_MISSING"):
        evidence.release_covered(manager, staging, "daily-entry")
    assert evidence.verify(staging.read("daily-entry"))["receipt"]["commit_id"] == head
    ProjectionCompanion(path, archive, files)(manager.verify(manager._current()[0]))
    from pathlib import Path
    original_unlink = Path.unlink
    def interrupted(self, *args, **kwargs):
        if self.name == "known.csv" and self.parent == evidence._directory("daily-entry"):
            raise OSError("injected interruption")
        return original_unlink(self, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", interrupted)
    with pytest.raises(OSError, match="injected"):
        evidence.release_covered(manager, staging, "daily-entry")
    monkeypatch.setattr(Path, "unlink", original_unlink)
    released = evidence.release_covered(manager, staging, "daily-entry")
    assert released["status"] == "PROJECTION_BATCH_COVERED_RELEASED"
    assert set(released["removed"]) == {"master", "known", "offline"}


def test_daily_then_detail_replay_matches_persistent_state(tmp_path):
    cfg = _cfg(tmp_path, mode="SQLITE_PRIMARY")
    path = cfg["storage"]["db_path"]
    baseline = commit_daily_bundle(cfg, _bundle(cfg, run_id="baseline"))
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        initialize_storage_ledger(db)
    archive = tmp_path / "archive"
    manager = BackupManager(path, archive, reserve_bytes=0)
    manager.run(date(2026, 8, 30))
    cfg["sqlite_backup_v1"] = {"enabled": True, "source_db": str(path),
        "archive_root": str(archive), "exact_daily_replay": True}
    staging = BatchStagingManager(archive / "batches")
    daily = commit_daily_bundle(cfg, replace(_bundle(cfg, run_id="daily-entry"), base_commit_id=baseline))
    for file in (cfg["paths"]["master"], cfg["paths"]["state"] / "known_skus.csv",
                 cfg["paths"]["state"] / "offline_skus.csv"):
        file.write_bytes(file.name.encode())
    acknowledge_compatibility_exports(cfg, daily)
    detail = apply_detail_corrections(path, parent_run_id="daily-entry", mode="APPLY",
                                      details_by_sku={"1001": {"spec_es": "20 cm"}}, staging=staging)
    acknowledge_compatibility_exports(cfg, detail["commit_id"])
    manager_restore = BackupRestoreManager(manager, tmp_path / "restore")
    recovery = BatchRecovery(manager_restore, staging, experimental_daily_replay=True)
    assert recovery.plan()["status"] == "READY"
    target = Path(recovery.restore_and_replay("candidate.sqlite3")["target"])
    with sqlite3.connect(path) as source, sqlite3.connect(target) as candidate:
        tables = [r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        differences = []
        for table in tables:
            quoted = '"' + table.replace('"', '""') + '"'
            if sorted(map(repr, source.execute(f"SELECT * FROM {quoted}").fetchall())) != sorted(
                    map(repr, candidate.execute(f"SELECT * FROM {quoted}").fetchall())):
                differences.append(table)
        assert not differences, differences


def test_approved_chinese_apply_replay_preserves_all_tables(tmp_path):
    from test_localization_correction_apply import _primary, _patch
    path = _primary(tmp_path)
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        initialize_storage_ledger(db)
    archive = tmp_path / "archive"
    manager = BackupManager(path, archive, reserve_bytes=0)
    manager.run(date(2026, 9, 8))
    staging = BatchStagingManager(archive / "batches")
    _patch(path, "reviewed-desc", "description", "旧描述", "新描述")
    result = apply_approved_localization_patches(path, patch_ids=["reviewed-desc"],
        expected_base_commit_id="C1", actor="human", run_id="apply-reviewed", staging=staging)
    projections = {name: tmp_path / (name + (".xlsx" if name == "master" else ".csv"))
                   for name in ("master", "known", "offline")}
    for name, file in projections.items():
        file.write_bytes(name.encode())
    mark_export_sync(path, result["commit_id"], **projections)
    batch = staging.read("apply-reviewed")
    evidence = ProjectionBatchEvidence(archive / "projection_batches")
    evidence.capture(path, batch, projections)
    target = Path(BackupRestoreManager(manager, tmp_path / "restore").restore("candidate.sqlite3")["target"])
    local = BatchStagingManager(tmp_path / "replay-stage")
    local.root.mkdir()
    shutil.copytree(batch.directory, local._directory(batch.batch_id))
    BatchRecovery._replay_batch(target, local, local._directory(batch.batch_id), batch.read_receipt())
    evidence.restore_isolated(batch, target=target, primary=path, restore_root=tmp_path / "restore")
    with sqlite3.connect(path) as source, sqlite3.connect(target) as candidate:
        tables = [r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        differences = []
        for table in tables:
            quoted = '"' + table.replace('"', '""') + '"'
            if sorted(map(repr, source.execute(f"SELECT * FROM {quoted}").fetchall())) != sorted(
                    map(repr, candidate.execute(f"SELECT * FROM {quoted}").fetchall())):
                differences.append(table)
        assert not differences, differences


def test_daily_then_approved_chinese_apply_replays_all_tables(tmp_path):
    from test_localization_correction_apply import _primary, _patch
    path = _primary(tmp_path)
    cfg = _cfg(tmp_path, mode="SQLITE_PRIMARY")
    cfg["storage"]["db_path"] = path
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE products SET canonical_id='ACT0001001' WHERE official_sku='1001'")
        initialize_storage_ledger(db)
    archive = tmp_path / "archive"
    manager = BackupManager(path, archive, reserve_bytes=0)
    manager.run(date(2026, 9, 8))
    cfg["sqlite_backup_v1"] = {"enabled": True, "source_db": str(path),
        "archive_root": str(archive), "exact_daily_replay": True}
    staging = BatchStagingManager(archive / "batches")
    from action_tracker.database.integration import _localization
    full = {"sku": "1001", "name_es": "Producto", "cat1_es": "Hogar", "cat2_es": "Almacenamiento",
            "spec_es": "2 unidades", "desc_es": "Texto de producto", "details_es": "Detalles"}
    partial = _bundle(cfg, run_id="daily-entry")
    localizations = tuple(_localization(full, "es") if row["language"] == "es" else row
                          for row in partial.localization_updates)
    mapping = {"name": "name_es", "cat1": "cat1_es", "cat2": "cat2_es", "spec": "spec_es",
               "description": "desc_es", "details": "details_es"}
    versions = tuple({**row, "facts": {field: {"raw": full[key], "normalized": full[key]}
                                      for field, key in mapping.items()}}
                     for row in partial.source_fact_versions)
    daily = commit_daily_bundle(cfg, replace(partial, base_commit_id="C1", localization_updates=localizations,
                                              source_fact_versions=versions))
    for file in (cfg["paths"]["master"], cfg["paths"]["state"] / "known_skus.csv",
                 cfg["paths"]["state"] / "offline_skus.csv"):
        file.write_bytes(file.name.encode())
    acknowledge_compatibility_exports(cfg, daily)
    _patch(path, "reviewed-desc", "description", "旧描述", "新描述", base=daily)
    applied = apply_approved_localization_patches(path, patch_ids=["reviewed-desc"],
        expected_base_commit_id=daily, actor="human", run_id="apply-reviewed", staging=staging)
    acknowledge_compatibility_exports(cfg, applied["commit_id"])
    restore = BackupRestoreManager(manager, tmp_path / "restore")
    recovery = BatchRecovery(restore, staging, experimental_daily_replay=True)
    assert recovery.plan()["status"] == "READY"
    target = Path(recovery.restore_and_replay("candidate.sqlite3")["target"])
    with sqlite3.connect(path) as source, sqlite3.connect(target) as candidate:
        tables = [r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        differences = []
        for table in tables:
            quoted = '"' + table.replace('"', '""') + '"'
            if sorted(map(repr, source.execute(f"SELECT * FROM {quoted}").fetchall())) != sorted(
                    map(repr, candidate.execute(f"SELECT * FROM {quoted}").fetchall())):
                differences.append(table)
        assert not differences, differences


def test_twenty_evidence_bound_batches_restore_every_persistent_table(tmp_path):
    from test_localization_correction_apply import _primary, _patch
    from action_tracker.database.integration import _localization
    path = _primary(tmp_path)
    cfg = _cfg(tmp_path, mode='SQLITE_PRIMARY')
    cfg['storage']['db_path'] = path
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute("UPDATE products SET canonical_id='ACT0001001' WHERE official_sku='1001'")
        initialize_storage_ledger(db)
    archive = tmp_path / 'archive'
    manager = BackupManager(path, archive, reserve_bytes=0)
    manager.run(date(2026, 9, 8))
    cfg['sqlite_backup_v1'] = {'enabled': True, 'source_db': str(path),
        'archive_root': str(archive), 'exact_daily_replay': True}
    staging = BatchStagingManager(archive / 'batches')
    for file in (cfg['paths']['master'], cfg['paths']['state'] / 'known_skus.csv',
                 cfg['paths']['state'] / 'offline_skus.csv'):
        file.write_bytes(file.name.encode())
    head = 'C1'
    for kind, field, initial, count in (('repair', 'description', '旧描述', 6),
                                        ('apply', 'name', '旧名', 5)):
        value = initial
        for index in range(count):
            patch_id = f'{kind}-patch-{index}'
            new_value = f'{field} {index}'
            _patch(path, patch_id, field, value, new_value, base=head)
            result = apply_approved_localization_patches(path, patch_ids=[patch_id],
                expected_base_commit_id=head, actor='human', run_id=f'{kind}-{index}', staging=staging)
            head, value = result['commit_id'], new_value
            acknowledge_compatibility_exports(cfg, head)
    full = {'sku': '1001', 'name_es': 'Producto', 'cat1_es': 'Hogar', 'cat2_es': 'Almacenamiento',
            'spec_es': '2 unidades', 'desc_es': 'Texto de producto', 'details_es': 'Detalles'}
    mapping = {'name': 'name_es', 'cat1': 'cat1_es', 'cat2': 'cat2_es', 'spec': 'spec_es',
               'description': 'desc_es', 'details': 'details_es'}
    for index in range(5):
        run_id = f'daily-{index}'
        partial = _bundle(cfg, run_id=run_id)
        localizations = tuple(_localization(full, 'es') if row['language'] == 'es' else row
                              for row in partial.localization_updates)
        versions = tuple({**row, 'facts': {field: {'raw': full[key], 'normalized': full[key]}
                                          for field, key in mapping.items()}}
                         for row in partial.source_fact_versions)
        head = commit_daily_bundle(cfg, replace(partial, base_commit_id=head,
            localization_updates=localizations, source_fact_versions=versions))
        acknowledge_compatibility_exports(cfg, head)
    for index in range(4):
        detail = apply_detail_corrections(path, parent_run_id=run_id, mode='APPLY',
            details_by_sku={'1001': {'spec_es': f'{20 + index} cm'}}, staging=staging)
        head, run_id = detail['commit_id'], detail['correction_run_id']
        acknowledge_compatibility_exports(cfg, head)
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'), staging,
                             experimental_daily_replay=True)
    assert recovery.plan()['status'] == 'READY'
    result = recovery.restore_and_replay('candidate.sqlite3')
    assert result['latest_commit_id'] == head and len(result['applied_batches']) == 20
    with sqlite3.connect(path) as source, sqlite3.connect(result['target']) as candidate:
        tables = [r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        differences = []
        for table in tables:
            quoted = '"' + table.replace('"', '""') + '"'
            if sorted(map(repr, source.execute(f'SELECT * FROM {quoted}').fetchall())) != sorted(
                    map(repr, candidate.execute(f'SELECT * FROM {quoted}').fetchall())):
                differences.append(table)
        assert not differences, differences
