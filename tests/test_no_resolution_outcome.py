"""CI_SAFE: empty provider results remain evidenced across interruption."""
from pathlib import Path
import json
from datetime import date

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
from action_tracker.operations.batch_staging import BatchStagingManager, attachment_filename
from action_tracker.operations.candidate_batch_worker import process_claimed_provider_batch
from action_tracker.operations.registry_state_fingerprint import registry_state_fingerprint
from action_tracker.operations.registry_delta_release import release_covered_leaf_delta
from action_tracker.operations.knowledge_snapshot_evidence import capture_configured_runtime_knowledge
from action_tracker.operations.provider_attempt_evidence import provider_attempt_for_claim
from action_tracker.operations.storage_foundation import StorageError
from test_registry_ingest_checkpoint import setup_committed_ingest


def test_empty_result_cannot_be_asserted_without_provider_evidence(tmp_path):
    path, manager, cfg, source = setup_committed_ingest(tmp_path)
    tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
    claim = {'source_run_id':source['source_run_id'], 'source_commit_id':source['source_commit_id'],
             'ingest_task_id':'ingest', 'worker_id':'workflow-v2:fixture', 'limit':1}
    item = tasks.run_configured_claim_task(cfg, path, 'claim', claim)['claimed'][0]
    request = {'item':item, 'claim_task_id':'claim', 'worker_id':claim['worker_id'],
               'cause':'NO_RESOLUTION', 'action':'BLOCK', 'retry':False, 'error':'NO_RESOLUTION'}
    with pytest.raises(StorageError, match='NO_RESOLUTION_EVIDENCE_INVALID'):
        tasks.run_configured_outcome_task(cfg, path, request)
    with connect(path) as db:
        assert db.execute('SELECT status FROM translation_queue WHERE queue_id=?', (item['queue_id'],)).fetchone()[0] == 'CLAIMED'


def test_nonempty_response_cannot_be_relabelled_empty(tmp_path):
    path, _, cfg, source = setup_committed_ingest(tmp_path)
    tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
    claim = {'source_run_id':source['source_run_id'], 'source_commit_id':source['source_commit_id'],
             'ingest_task_id':'ingest', 'worker_id':'workflow-v2:fixture', 'limit':1}
    item = tasks.run_configured_claim_task(cfg, path, 'claim', claim)['claimed'][0]
    directory = tmp_path / 'dictionary'; directory.mkdir()
    (directory / 'custom.csv').write_text('source,target\nProducto,商品\n', encoding='utf8')
    cfg['paths']['dictionary'] = str(directory)
    engine = LocalizationEngine(knowledge=KnowledgeLoader(directory).load())
    snapshot = capture_configured_runtime_knowledge(cfg, engine)
    provider = FakeTranslationProvider(mapping={'name':'商品'}, provider='qwen_mt', model='fixture')
    attempt = provider_attempt_for_claim(cfg, path, provider, claim_task_id='claim', queue_id=item['queue_id'],
        phase='initial', attempt_number=1, knowledge_sha256=snapshot['knowledge_sha256'])
    registry = LocalizationRegistry(path, role='PRIMARY')
    resolver = TranslationResolver(db_path=path, registry=registry, provider=attempt, engine=engine)
    worker = TranslationQueueWorker(registry, resolver)
    record = worker._source_record(item)
    plan = engine.resolve(record)
    assert resolver.resolve_field(record, 'name', allow_provider=True, context=plan.context).value == '商品'
    request = {'item':item, 'claim_task_id':'claim', 'worker_id':claim['worker_id'],
               'cause':'NO_RESOLUTION', 'action':'BLOCK', 'retry':False, 'error':'NO_RESOLUTION'}
    with pytest.raises(StorageError, match='NO_RESOLUTION_RESULT_CHANGED'):
        tasks.run_configured_no_resolution(cfg, path, request, engine=engine, attempt=attempt)
    with connect(path) as db:
        assert db.execute('SELECT status FROM translation_queue WHERE queue_id=?', (item['queue_id'],)).fetchone()[0] == 'CLAIMED'
    resolver.close()


@pytest.mark.parametrize('interruption', ['prepared', 'receipt'])
def test_empty_provider_response_is_bound_and_recovered(tmp_path, monkeypatch, interruption):
    path, manager, cfg, source = setup_committed_ingest(tmp_path)
    tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
    claim = {'source_run_id':source['source_run_id'], 'source_commit_id':source['source_commit_id'],
             'ingest_task_id':'ingest', 'worker_id':'workflow-v2:fixture', 'limit':1}
    item = tasks.run_configured_claim_task(cfg, path, 'claim', claim)['claimed'][0]
    directory = tmp_path / 'dictionary'; directory.mkdir()
    (directory / 'custom.csv').write_text('source,target\nProducto,商品\n', encoding='utf8')
    cfg['paths']['dictionary'] = str(directory)
    engine = LocalizationEngine(knowledge=KnowledgeLoader(directory).load())
    class EmptyProvider(FakeTranslationProvider):
        def __init__(self):
            super().__init__(mapping={'name':''}, provider='qwen_mt', model='fixture')
            self.calls = 0
        def translate(self, request):
            self.calls += 1
            return super().translate(request)
    provider = EmptyProvider()
    registry = LocalizationRegistry(path, role='PRIMARY')
    resolver = TranslationResolver(db_path=path, registry=registry, provider=provider, engine=engine)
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
    task_id = tasks.outcome_task_id('claim', item['queue_id'])
    batch = BatchStagingManager(manager.root / 'registry_tasks').read(task_id)
    payload = json.loads((batch.directory / 'payload.json').read_text(encoding='utf8'))
    response_file = batch.directory / attachment_filename(payload['outcome_request']['resolution_proof']['provider_result_sha256'])
    original_response = response_file.read_bytes()
    response_file.write_bytes(b'tampered')
    with pytest.raises(StorageError, match='STORAGE_STAGED_BATCH_DAMAGED'):
        process_claimed_provider_batch(cfg, path, claim_task_id='claim', claim=claim, worker=worker)
    response_file.write_bytes(original_response)
    with connect(path) as db:
        old = db.execute("SELECT spec FROM product_localizations WHERE official_sku=? AND language='es'", (item['official_sku'],)).fetchone()[0]
        db.execute("UPDATE product_localizations SET spec='changed' WHERE official_sku=? AND language='es'", (item['official_sku'],))
    with pytest.raises(StorageError, match='QUEUE_OUTCOME_OFFICIAL_SOURCE_CHANGED'):
        process_claimed_provider_batch(cfg, path, claim_task_id='claim', claim=claim, worker=worker)
    with connect(path) as db:
        db.execute("UPDATE product_localizations SET spec=? WHERE official_sku=? AND language='es'", (old, item['official_sku']))
    assert process_claimed_provider_batch(cfg, path, claim_task_id='claim', claim=claim, worker=worker).blocked == 1
    assert provider.calls == 1
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(path) as original, connect(Path(restored['target'])) as replayed:
        assert registry_state_fingerprint(original) == registry_state_fingerprint(replayed)
        assert replayed.execute('SELECT status,last_error FROM translation_queue WHERE queue_id=?', (item['queue_id'],)).fetchone()[:] == ('BLOCKED','NO_RESOLUTION')
    if interruption == 'receipt':
        manager.run(date(2026,8,31))
        assert release_covered_leaf_delta(manager, task_id)['status'] == 'COVERED_LEAF_DELTA_RELEASED'
        assert process_claimed_provider_batch(cfg, path, claim_task_id='claim', claim=claim, worker=worker).blocked == 1
        assert provider.calls == 1
        recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore-covered'),
            BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
        restored = recovery.restore_and_replay('candidate.sqlite3')
        with connect(path) as original, connect(Path(restored['target'])) as replayed:
            assert registry_state_fingerprint(original) == registry_state_fingerprint(replayed)
    resolver.close()
