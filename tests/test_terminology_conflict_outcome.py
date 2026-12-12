"""CI_SAFE: locally detected terminology conflicts remain recoverable."""
from datetime import date
from pathlib import Path

import pytest

from action_tracker.database.connection import connect
from action_tracker.localization.engine import LocalizationEngine
from action_tracker.localization.knowledge import KnowledgeLoader
from action_tracker.localization.providers.base import FakeTranslationProvider
from action_tracker.localization.registry.repository import LocalizationRegistry
from action_tracker.localization.resolver import TranslationResolver
from action_tracker.localization.worker import TranslationQueueWorker
from action_tracker.operations import registry_approval_batch as tasks
from action_tracker.operations.backup_restore import BackupRestoreManager
from action_tracker.operations.batch_recovery import BatchRecovery
from action_tracker.operations.batch_staging import BatchStagingManager
from action_tracker.operations.candidate_batch_worker import process_claimed_provider_batch
from action_tracker.operations.registry_state_fingerprint import registry_state_fingerprint
from action_tracker.operations.registry_delta_release import release_covered_leaf_delta
from action_tracker.operations.storage_foundation import StorageError
from test_registry_ingest_checkpoint import setup_committed_ingest


def test_conflict_cannot_be_asserted_when_terms_do_not_conflict(tmp_path):
    path, _, cfg, source = setup_committed_ingest(tmp_path)
    tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
    claim = {'source_run_id':source['source_run_id'], 'source_commit_id':source['source_commit_id'],
             'ingest_task_id':'ingest', 'worker_id':'workflow-v2:fixture', 'limit':1}
    item = tasks.run_configured_claim_task(cfg, path, 'claim', claim)['claimed'][0]
    directory = tmp_path / 'dictionary'; directory.mkdir()
    (directory / 'custom.csv').write_text('source,target\nProducto,商品\n', encoding='utf8')
    cfg['paths']['dictionary'] = str(directory)
    engine = LocalizationEngine(knowledge=KnowledgeLoader(directory).load())
    request = {'item':item, 'claim_task_id':'claim', 'worker_id':claim['worker_id'],
               'cause':'NO_RESOLUTION', 'action':'BLOCK', 'retry':False, 'error':'NO_RESOLUTION'}
    with pytest.raises(StorageError, match='NO_RESOLUTION_PROVIDER_UNEXPECTED'):
        tasks.run_configured_no_resolution(cfg, path, request, engine=engine, attempt=None,
                                           resolution_source='terminology_conflict')
    with connect(path) as db:
        assert db.execute('SELECT status FROM translation_queue WHERE queue_id=?', (item['queue_id'],)).fetchone()[0] == 'CLAIMED'


@pytest.mark.parametrize('interruption', ['prepared', 'receipt'])
def test_conflicting_terms_block_without_provider_and_restore(tmp_path, monkeypatch, interruption):
    path, manager, cfg, source = setup_committed_ingest(tmp_path)
    registry = LocalizationRegistry(path, role='PRIMARY')
    first = registry.add_term('Producto', '商品', field_scope='name', approval_status='APPROVED', priority=5)
    registry.add_term('Producto', '产品', field_scope='name', approval_status='APPROVED', priority=5)
    manager.run(date(2026,8,31))
    tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
    claim = {'source_run_id':source['source_run_id'], 'source_commit_id':source['source_commit_id'],
             'ingest_task_id':'ingest', 'worker_id':'workflow-v2:fixture', 'limit':1}
    item = tasks.run_configured_claim_task(cfg, path, 'claim', claim)['claimed'][0]
    directory = tmp_path / 'dictionary'; directory.mkdir()
    (directory / 'custom.csv').write_text('source,target\nProducto,商品\n', encoding='utf8')
    cfg['paths']['dictionary'] = str(directory)
    engine = LocalizationEngine(knowledge=KnowledgeLoader(directory).load())
    class NoCall(FakeTranslationProvider):
        def translate(self, request):
            pytest.fail('conflicting terminology must not invoke provider')
    resolver = TranslationResolver(db_path=path, registry=registry, provider=NoCall(), engine=engine)
    worker = TranslationQueueWorker(registry, resolver)
    if interruption == 'prepared':
        stage = BatchStagingManager.stage
        def interrupt(self, **kwargs):
            result = stage(self, **kwargs)
            if kwargs.get('batch_id') == tasks.outcome_task_id('claim', item['queue_id']):
                raise RuntimeError('prepared interruption')
            return result
        monkeypatch.setattr(BatchStagingManager, 'stage', interrupt)
        expected = 'QUEUE_OUTCOME_STAGING_FAILED'
    else:
        publish = tasks._publish_json
        def fail_receipt(file, value):
            if file.name == 'registry_committed.json':
                raise OSError('receipt interruption')
            return publish(file, value)
        monkeypatch.setattr(tasks, '_publish_json', fail_receipt)
        expected = 'QUEUE_OUTCOME_RECEIPT_PENDING'
    with pytest.raises(StorageError, match=expected):
        process_claimed_provider_batch(cfg, path, claim_task_id='claim', claim=claim, worker=worker)
    if interruption == 'prepared':
        monkeypatch.setattr(BatchStagingManager, 'stage', stage)
    else:
        monkeypatch.setattr(tasks, '_publish_json', publish)
    with connect(path) as db:
        db.execute("UPDATE terminology_entries SET target_term='变更' WHERE term_id=?", (first,))
    expected_change = 'QUEUE_OUTCOME_PREPARED_BASELINE_CHANGED' if interruption == 'prepared' else 'QUEUE_OUTCOME_QA_RESTORED_MISMATCH'
    with pytest.raises(StorageError, match=expected_change):
        process_claimed_provider_batch(cfg, path, claim_task_id='claim', claim=claim, worker=worker)
    with connect(path) as db:
        db.execute("UPDATE terminology_entries SET target_term='商品' WHERE term_id=?", (first,))
    assert process_claimed_provider_batch(cfg, path, claim_task_id='claim', claim=claim, worker=worker).blocked == 1
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(path) as original, connect(Path(restored['target'])) as replayed:
        assert registry_state_fingerprint(original) == registry_state_fingerprint(replayed)
        assert replayed.execute('SELECT status,last_error FROM translation_queue WHERE queue_id=?', (item['queue_id'],)).fetchone()[:] == ('BLOCKED','NO_RESOLUTION')
    if interruption == 'receipt':
        manager.run(date(2026,9,1))
        assert release_covered_leaf_delta(manager, tasks.outcome_task_id('claim', item['queue_id']))['status'] == 'COVERED_LEAF_DELTA_RELEASED'
        assert process_claimed_provider_batch(cfg, path, claim_task_id='claim', claim=claim, worker=worker).blocked == 1
        recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore-covered'),
            BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
        restored = recovery.restore_and_replay('candidate.sqlite3')
        with connect(path) as original, connect(Path(restored['target'])) as replayed:
            assert registry_state_fingerprint(original) == registry_state_fingerprint(replayed)
    resolver.close()
