"""CI_SAFE: pre-batch approval changes must be observable by recovery."""
import sqlite3
from dataclasses import replace
from datetime import date
import pytest

from action_tracker.database.connection import connect
from action_tracker.localization.registry.repository import LocalizationRegistry
from action_tracker.operations.registry_state_fingerprint import registry_state_fingerprint
from action_tracker.operations.storage_foundation import StorageError


def test_registry_fingerprint_detects_uncovered_approval(tmp_path):
    source = tmp_path / 'source.sqlite3'
    registry = LocalizationRegistry(source, role='PRIMARY')
    with connect(source) as db:
        db.execute("INSERT INTO products(canonical_id,official_sku,status) VALUES('c1','1001','CURRENT')")
    baseline = tmp_path / 'baseline.sqlite3'
    with sqlite3.connect(source) as src, sqlite3.connect(baseline) as dst:
        src.backup(dst)
    with connect(source) as db:
        before = registry_state_fingerprint(db)
    with connect(baseline) as db:
        assert registry_state_fingerprint(db) == before
    registry.ingest_records([{'sku':'1001', 'name_es':'Producto'}],
                            source_run_id='uncovered', observed_at='2026-12-11')
    with connect(source) as db:
        unit = db.execute("SELECT unit_id FROM translation_units WHERE field_name='name_es'").fetchone()[0]
    revision = registry.record_revision(unit_id=unit, target_text='商品', provider='fixture', model='fixture',
        request_hash='r', response_hash='s', qa_status='PASS', review_status='HUMAN_REVIEWED')
    assert registry.approve_revision(revision, actor='human:fixture')
    with connect(source) as db:
        after = registry_state_fingerprint(db)
    assert before != after
    assert before['tables']['translation_revisions']['rows'] == 0
    assert after['tables']['translation_revisions']['rows'] == 1
    registry.close()


def test_uncovered_approval_is_staged_and_restored_before_daily_replay(tmp_path):
    from test_database_integration import _bundle, _cfg
    from action_tracker.database.integration import acknowledge_compatibility_exports, commit_daily_bundle
    from action_tracker.database.storage_ledger import initialize_storage_ledger
    from action_tracker.operations.backup_manager import BackupManager
    from action_tracker.operations.backup_restore import BackupRestoreManager
    from action_tracker.operations.batch_recovery import BatchRecovery
    from action_tracker.operations.batch_staging import BatchStagingManager
    cfg = _cfg(tmp_path, mode='SQLITE_PRIMARY')
    path = cfg['storage']['db_path']
    baseline = commit_daily_bundle(cfg, _bundle(cfg, run_id='baseline'))
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        initialize_storage_ledger(db)
    archive = tmp_path / 'archive'
    manager = BackupManager(path, archive, reserve_bytes=0)
    manager.run(date(2026, 8, 30))
    registry = LocalizationRegistry(path, role='PRIMARY')
    registry.ingest_records([{'sku':'1001', 'name_es':'Producto', 'spec_es':'old'}],
                            source_run_id='uncovered', observed_at='2026-08-29')
    with connect(path) as db:
        unit = db.execute("SELECT unit_id FROM translation_units WHERE field_name='name_es'").fetchone()[0]
    revision = registry.record_revision(unit_id=unit, target_text='商品', provider='fixture', model='fixture',
        request_hash='r', response_hash='s', qa_status='PASS', review_status='HUMAN_REVIEWED')
    assert registry.approve_revision(revision, actor='human:fixture')
    registry.close()
    cfg['sqlite_backup_v1'] = {'enabled': True, 'source_db': str(path),
        'archive_root': str(archive), 'exact_daily_replay': True}
    head = commit_daily_bundle(cfg, replace(_bundle(cfg, run_id='daily-entry'), base_commit_id=baseline))
    for file in (cfg['paths']['master'], cfg['paths']['state'] / 'known_skus.csv',
                 cfg['paths']['state'] / 'offline_skus.csv'):
        file.write_bytes(file.name.encode())
    acknowledge_compatibility_exports(cfg, head)
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
                             BatchStagingManager(archive / 'batches'), experimental_daily_replay=True)
    result = recovery.restore_and_replay('candidate.sqlite3')
    with connect(path) as original, connect(tmp_path / 'restore' / 'candidate.sqlite3') as restored:
        assert registry_state_fingerprint(original) == registry_state_fingerprint(restored)
        assert restored.execute('SELECT COUNT(*) FROM translation_revisions WHERE revision_id=?', (revision,)).fetchone()[0] == 1


def test_delta_size_limit_blocks_commit_without_discarding_uncovered_approval(tmp_path):
    from test_database_integration import _bundle, _cfg
    from action_tracker.database.integration import commit_daily_bundle
    from action_tracker.database.storage_ledger import initialize_storage_ledger
    from action_tracker.operations.backup_manager import BackupManager
    cfg = _cfg(tmp_path, mode='SQLITE_PRIMARY')
    path = cfg['storage']['db_path']
    baseline = commit_daily_bundle(cfg, _bundle(cfg, run_id='baseline'))
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        initialize_storage_ledger(db)
    archive = tmp_path / 'archive'
    BackupManager(path, archive, reserve_bytes=0).run(date(2026, 8, 30))
    registry = LocalizationRegistry(path, role='PRIMARY')
    registry.ingest_records([{'sku':'1001', 'name_es':'Producto'}], source_run_id='uncovered', observed_at='2026-08-29')
    registry.close()
    cfg['sqlite_backup_v1'] = {'enabled': True, 'source_db': str(path), 'archive_root': str(archive),
                               'exact_daily_replay': True, 'max_registry_delta_bytes': 1}
    bundle = replace(_bundle(cfg, run_id='daily-blocked'), base_commit_id=baseline)
    with pytest.raises(StorageError, match='REGISTRY_DELTA_SIZE_LIMIT'):
        commit_daily_bundle(cfg, bundle)
    with connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM commit_batches WHERE run_id='daily-blocked'").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM storage_commit_ledger WHERE batch_id='daily-blocked'").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM translation_source_versions WHERE source_run_id='uncovered'").fetchone()[0] == 1


def test_approval_and_audit_event_are_atomic(tmp_path):
    path = tmp_path / 'primary.sqlite3'
    registry = LocalizationRegistry(path, role='PRIMARY')
    with connect(path) as db:
        db.execute("INSERT INTO products(canonical_id,official_sku,status) VALUES('c1','1001','CURRENT')")
    registry.ingest_records([{'sku':'1001','name_es':'Producto'}], source_run_id='r', observed_at='2026-12-11')
    with connect(path) as db:
        unit = db.execute("SELECT unit_id FROM translation_units WHERE field_name='name_es'").fetchone()[0]
    revision = registry.record_revision(unit_id=unit, target_text='商品', provider='fixture', model='fixture',
        request_hash='r', response_hash='s', qa_status='PASS', review_status='PENDING')
    with connect(path) as db:
        db.execute("CREATE TRIGGER fail_approval BEFORE INSERT ON translation_revision_events "
                   "WHEN NEW.event_type='APPROVED' BEGIN SELECT RAISE(ABORT,'injected'); END")
    with pytest.raises(sqlite3.IntegrityError, match='injected'):
        registry.approve_revision(revision, actor='human:fixture')
    with connect(path) as db:
        assert db.execute('SELECT review_status FROM translation_revisions WHERE revision_id=?', (revision,)).fetchone()[0] == 'PENDING'
        assert db.execute('SELECT COUNT(*) FROM translation_revision_events WHERE revision_id=?', (revision,)).fetchone()[0] == 0
        db.execute('DROP TRIGGER fail_approval')
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        assert registry.approve_revision(revision, actor='human:fixture', transaction=db)
        assert db.execute("SELECT COUNT(*) FROM translation_revision_events WHERE revision_id=? AND event_type='APPROVED'", (revision,)).fetchone()[0] == 1
        db.rollback()
    with connect(path) as db:
        assert db.execute('SELECT review_status FROM translation_revisions WHERE revision_id=?', (revision,)).fetchone()[0] == 'PENDING'
    registry.close()
