"""CI_SAFE: delegated PREPARED approval remains source and grant bound."""
from datetime import date
from pathlib import Path

import pytest

from action_tracker.database.connection import connect
from action_tracker.database.storage_ledger import initialize_storage_ledger
from action_tracker.operations import registry_approval_batch as tasks
from action_tracker.operations.backup_manager import BackupManager
from action_tracker.operations.backup_restore import BackupRestoreManager
from action_tracker.operations.batch_recovery import BatchRecovery
from action_tracker.operations.batch_staging import BatchStagingManager, attachment_filename
from action_tracker.operations.storage_foundation import StorageError
from test_current_delegated_approval import current_fixture
from test_historical_delegated_approval import fixture as historical_fixture


@pytest.mark.parametrize('kind', ['current', 'historical'])
def test_prepared_delegation_rechecks_evidence_and_restores(tmp_path, monkeypatch, kind):
    path, registry, _, revision, grant = (current_fixture if kind == 'current' else historical_fixture)(tmp_path)
    registry.close()
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        initialize_storage_ledger(db)
    manager = BackupManager(path, tmp_path / 'archive', reserve_bytes=0)
    manager.run(date(2026,12,8))
    if kind == 'current':
        with connect(path) as db:
            db.execute("UPDATE translation_units SET freshness_status='STALE' WHERE current_revision_id=?", (revision,))
    cfg = {'sqlite_backup_v1':{'enabled':True, 'source_db':str(path), 'archive_root':str(manager.root),
                                'exact_daily_replay':True, 'reserve_bytes':0}}
    options = {'actor':grant['actor'], 'grant':grant, 'refresh_freshness':kind == 'current'}
    stage = BatchStagingManager.stage
    def interrupt(self, **kwargs):
        result = stage(self, **kwargs)
        if kwargs.get('batch_id') == 'delegated-prepared':
            raise RuntimeError('prepared interruption')
        return result
    monkeypatch.setattr(BatchStagingManager, 'stage', interrupt)
    with pytest.raises(RuntimeError, match='prepared interruption'):
        tasks.run_configured_delegated_task(cfg, path, 'delegated-prepared', [revision], **options)
    monkeypatch.setattr(BatchStagingManager, 'stage', stage)
    batch = BatchStagingManager(manager.root / 'registry_tasks').read('delegated-prepared')
    evidence = batch.directory / attachment_filename(grant['reviews'][revision]['evidence_sha256'])
    original_evidence = evidence.read_bytes()
    evidence.write_bytes(b'tampered')
    with pytest.raises(StorageError, match='STORAGE_STAGED_BATCH_DAMAGED'):
        tasks.run_configured_delegated_task(cfg, path, 'delegated-prepared', [revision], **options)
    evidence.write_bytes(original_evidence)
    with connect(path) as db:
        db.execute("UPDATE translation_revisions SET qa_status='FAIL' WHERE revision_id=?", (revision,))
    with pytest.raises(StorageError, match='REGISTRY_DELEGATED_PREPARED_BASELINE_CHANGED'):
        tasks.run_configured_delegated_task(cfg, path, 'delegated-prepared', [revision], **options)
    with connect(path) as db:
        db.execute("UPDATE translation_revisions SET qa_status='PASS' WHERE revision_id=?", (revision,))
        original = db.execute("SELECT spec FROM product_localizations WHERE official_sku='1001' AND language='es'").fetchone()[0]
        db.execute("UPDATE product_localizations SET spec='changed' WHERE official_sku='1001' AND language='es'")
    with pytest.raises(PermissionError, match='DELEGATION_CURRENT_SOURCE_MISMATCH'):
        tasks.run_configured_delegated_task(cfg, path, 'delegated-prepared', [revision], **options)
    with connect(path) as db:
        db.execute("UPDATE product_localizations SET spec=? WHERE official_sku='1001' AND language='es'", (original,))
    publish = tasks._publish_json
    def fail_receipt(file, value):
        if file.name == 'registry_committed.json':
            raise OSError('receipt unavailable')
        return publish(file, value)
    monkeypatch.setattr(tasks, '_publish_json', fail_receipt)
    assert tasks.run_configured_delegated_task(cfg, path, 'delegated-prepared', [revision], **options)['status'] == 'COMMITTED_RECEIPT_PENDING'
    monkeypatch.setattr(tasks, '_publish_json', publish)
    assert tasks.resume_prepared_delegated(manager, 'delegated-prepared')['status'] == 'ALREADY_COMMITTED'
    assert tasks.run_configured_delegated_task(cfg, path, 'delegated-prepared', [revision], **options)['status'] == 'ALREADY_COMMITTED'
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(Path(restored['target'])) as db:
        assert db.execute('SELECT review_status FROM translation_revisions WHERE revision_id=?', (revision,)).fetchone()[0] == 'APPROVED'
        assert db.execute("SELECT COUNT(*) FROM translation_revision_events WHERE revision_id=? AND event_type='OWNER_DELEGATED_APPROVED'", (revision,)).fetchone()[0] == 1
