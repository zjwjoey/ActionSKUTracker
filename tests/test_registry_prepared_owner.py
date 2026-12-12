"""CI_SAFE: manual review PREPARED tasks retain evidence and resume once."""
import csv
from pathlib import Path

import pytest

from action_tracker.database.connection import connect
from action_tracker.localization.registry.repository import LocalizationRegistry
from action_tracker.operations.backup_restore import BackupRestoreManager
from action_tracker.operations.batch_recovery import BatchRecovery
from action_tracker.operations.batch_staging import BatchStagingManager
from action_tracker.operations.storage_foundation import StorageError
from action_tracker.workflow_v2.review_approval import apply_owner_decisions_csv
from test_registry_approval_batch import prepared


@pytest.mark.parametrize('edited', [False, True])
def test_owner_prepared_task_checks_inputs_and_restores(tmp_path, monkeypatch, edited):
    path, manager, revision = prepared(tmp_path)
    registry = LocalizationRegistry(path, role='PRIMARY')
    with connect(path) as db:
        source = db.execute('SELECT source_hash FROM translation_revisions WHERE revision_id=?', (revision,)).fetchone()[0]
    review = {'sku':'1001', 'field_name':'name_es', 'revision_id':revision, 'source_hash':source, 'reviewed_value':'商品'}
    decision = {'sku':'1001', 'field_name':'name_es', 'owner_decision':'EDIT_AND_APPROVE' if edited else 'APPROVE',
                'target_text':'新名称' if edited else '商品', 'source_hash':source, 'parent_revision_id':revision, 'owner_note':'review'}
    review_file, decision_file = tmp_path / 'review.csv', tmp_path / 'decisions.csv'
    for file, row in ((review_file, review), (decision_file, decision)):
        with file.open('w', encoding='utf-8-sig', newline='') as handle:
            writer = csv.DictWriter(handle, fieldnames=list(row))
            writer.writeheader()
            writer.writerow(row)
    stage = BatchStagingManager.stage
    def interrupt(self, **kwargs):
        result = stage(self, **kwargs)
        if kwargs.get('batch_id', '').startswith('owner-review-'):
            raise RuntimeError('prepared interruption')
        return result
    monkeypatch.setattr(BatchStagingManager, 'stage', interrupt)
    with pytest.raises(RuntimeError, match='prepared interruption'):
        apply_owner_decisions_csv(registry, review_file, decision_file, actor='human:fixture', approval_manager=manager)
    monkeypatch.setattr(BatchStagingManager, 'stage', stage)
    with connect(path) as db:
        old = db.execute("SELECT spec FROM product_localizations WHERE official_sku='1001' AND language='es'").fetchone()[0]
        db.execute("UPDATE product_localizations SET spec='changed' WHERE official_sku='1001' AND language='es'")
    with pytest.raises(StorageError, match='OWNER_PREPARED_OFFICIAL_SOURCE_CHANGED'):
        apply_owner_decisions_csv(registry, review_file, decision_file, actor='human:fixture', approval_manager=manager)
    with connect(path) as db:
        db.execute("UPDATE product_localizations SET spec=? WHERE official_sku='1001' AND language='es'", (old,))
    result = apply_owner_decisions_csv(registry, review_file, decision_file, actor='human:fixture', approval_manager=manager)
    assert result['recovery_task']['status'] == 'COMMITTED'
    approved = result['actions'][0]['revision_id']
    assert result['actions'][0]['status'] == ('APPROVED_EDIT' if edited else 'APPROVED_EXISTING')
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(Path(restored['target'])) as db:
        assert tuple(db.execute('SELECT target_text,review_status FROM translation_revisions WHERE revision_id=?', (approved,)).fetchone()) == (decision['target_text'], 'APPROVED')
        assert db.execute("SELECT COUNT(*) FROM translation_revision_events WHERE revision_id=? AND event_type='APPROVED'", (approved,)).fetchone()[0] == 1
    registry.close()


@pytest.mark.parametrize('edited', [False, True])
def test_owner_receipt_loss_does_not_repeat_approval(tmp_path, monkeypatch, edited):
    from action_tracker.operations import registry_approval_batch as tasks
    path, manager, revision = prepared(tmp_path)
    registry = LocalizationRegistry(path, role='PRIMARY')
    with connect(path) as db:
        source = db.execute('SELECT source_hash FROM translation_revisions WHERE revision_id=?', (revision,)).fetchone()[0]
    review = {'sku':'1001', 'field_name':'name_es', 'revision_id':revision, 'source_hash':source, 'reviewed_value':'商品'}
    decision = {'sku':'1001', 'field_name':'name_es', 'owner_decision':'EDIT_AND_APPROVE' if edited else 'APPROVE',
                'target_text':'新名称' if edited else '商品', 'source_hash':source, 'parent_revision_id':revision}
    review_file, decision_file = tmp_path / 'review.csv', tmp_path / 'decisions.csv'
    for file, row in ((review_file, review), (decision_file, decision)):
        with file.open('w', encoding='utf-8-sig', newline='') as handle:
            writer = csv.DictWriter(handle, fieldnames=list(row)); writer.writeheader(); writer.writerow(row)
    publish = tasks._publish_json
    def fail_receipt(file, value):
        if file.name == 'registry_committed.json':
            raise OSError('receipt unavailable')
        return publish(file, value)
    monkeypatch.setattr(tasks, '_publish_json', fail_receipt)
    with pytest.raises(StorageError, match='OWNER_APPROVAL_RECEIPT_PENDING'):
        apply_owner_decisions_csv(registry, review_file, decision_file, actor='human:fixture', approval_manager=manager)
    monkeypatch.setattr(tasks, '_publish_json', publish)
    result = apply_owner_decisions_csv(registry, review_file, decision_file, actor='human:fixture', approval_manager=manager)
    assert result['actions'][0]['status'] == 'ALREADY_APPROVED'
    approved = result['actions'][0]['revision_id']
    with connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM translation_revision_events WHERE revision_id=? AND event_type='APPROVED'", (approved,)).fetchone()[0] == 1
    registry.close()
