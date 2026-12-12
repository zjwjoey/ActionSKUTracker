"""CI_SAFE: queue outcomes are transactional and replayable in isolation."""
from pathlib import Path

import pytest

from action_tracker.database.connection import connect
from action_tracker.operations import registry_approval_batch as tasks
from action_tracker.operations.backup_restore import BackupRestoreManager
from action_tracker.operations.batch_recovery import BatchRecovery
from action_tracker.operations.batch_staging import BatchStagingManager
from action_tracker.operations.registry_state_fingerprint import registry_state_fingerprint
from action_tracker.operations.storage_foundation import StorageError
from test_registry_ingest_checkpoint import setup_committed_ingest
from action_tracker.localization.providers.base import FakeTranslationProvider, ProviderError, TranslationRequest
from action_tracker.operations.provider_attempt_evidence import provider_attempt_for_claim


@pytest.mark.parametrize(('action','retry'), [('BLOCK',False),('FAIL',True),('FAIL',False)])
def test_queue_outcome_without_cause_evidence_is_rejected(tmp_path, action, retry):
    path, manager, cfg, source = setup_committed_ingest(tmp_path)
    tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
    claim = {'source_run_id':source['source_run_id'], 'source_commit_id':source['source_commit_id'],
             'ingest_task_id':'ingest', 'worker_id':'workflow-v2:fixture', 'limit':1}
    item = tasks.run_configured_claim_task(cfg, path, 'claim', claim)['claimed'][0]
    request = {'item':item, 'claim_task_id':'claim', 'worker_id':claim['worker_id'],
               'action':action, 'retry':retry, 'error':'fixture evidence'}
    with pytest.raises(StorageError, match='CLAIM_EVIDENCE_INVALID'):
        tasks.apply_approval_task(manager, 'bad-outcome', [], actor='service:workflow-v2-outcome',
                                  outcome_request={**request, 'worker_id':'other'})
    with pytest.raises(StorageError, match='QUEUE_OUTCOME_CAUSE_UNPROVEN'):
        tasks.apply_approval_task(manager, 'outcome', [], actor='service:workflow-v2-outcome', outcome_request=request)
    with connect(path) as db:
        assert db.execute('SELECT status,retry_count FROM translation_queue WHERE queue_id=?', (item['queue_id'],)).fetchone()[:] == ('CLAIMED', 0)


def test_outcome_without_cause_cannot_be_staged_as_retry(tmp_path):
    path, manager, cfg, source = setup_committed_ingest(tmp_path)
    tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
    claim = {'source_run_id':source['source_run_id'], 'source_commit_id':source['source_commit_id'],
             'ingest_task_id':'ingest', 'worker_id':'workflow-v2:fixture', 'limit':1}
    item = tasks.run_configured_claim_task(cfg, path, 'claim', claim)['claimed'][0]
    request = {'item':item, 'claim_task_id':'claim', 'worker_id':claim['worker_id'],
               'action':'FAIL', 'retry':True, 'error':'fixture retry'}
    with pytest.raises(StorageError, match='QUEUE_OUTCOME_CAUSE_UNPROVEN'):
        tasks.run_configured_outcome_task(cfg, path, request)
    with connect(path) as db:
        assert db.execute('SELECT status,retry_count FROM translation_queue WHERE queue_id=?', (item['queue_id'],)).fetchone()[:] == ('CLAIMED', 0)


def test_terminal_provider_failure_has_bound_evidence_and_replays(tmp_path):
    path, manager, cfg, source = setup_committed_ingest(tmp_path)
    tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
    claim = {'source_run_id':source['source_run_id'], 'source_commit_id':source['source_commit_id'],
             'ingest_task_id':'ingest', 'worker_id':'workflow-v2:fixture', 'limit':1}
    item = tasks.run_configured_claim_task(cfg, path, 'claim', claim)['claimed'][0]
    class FailedProvider(FakeTranslationProvider):
        def translate(self, request):
            raise ProviderError('BAD_REQUEST', 'invalid', retryable=False, provider='fake', model='fixture', request_hash='req')
    attempt = provider_attempt_for_claim(cfg, path, FailedProvider(), claim_task_id='claim',
                                         queue_id=item['queue_id'], phase='initial', attempt_number=1)
    field = item['requested_fields']
    source_key = {'name':'name_es', 'cat1':'cat1_es', 'cat2':'cat2_es', 'spec':'spec_es',
                  'description':'desc_es', 'details':'details_es'}[field]
    raw_request = TranslationRequest(sku=item['official_sku'], fields={field:source['records'][0][source_key]},
                                     requested_fields=(field,), source_hash=item['source_hash'])
    with pytest.raises(ProviderError, match='invalid'):
        attempt.translate(raw_request)
    evidence = attempt.export_evidence()
    intent_hash = next(digest for digest, path_ in evidence['attachments'].items() if path_.name == 'intent.json')
    result_hash = next(digest for digest, path_ in evidence['attachments'].items() if path_.name == 'result.json')
    request = {'item':item, 'claim_task_id':'claim', 'worker_id':claim['worker_id'], 'action':'FAIL',
               'retry':False, 'error':'BAD_REQUEST:invalid', 'cause':'PROVIDER_TERMINAL',
               'provider_intent_sha256':intent_hash, 'provider_result_sha256':result_hash}
    with pytest.raises(StorageError, match='PROVIDER_EVIDENCE_INVALID'):
        tasks.run_configured_outcome_task(cfg, path, {**request, 'error':'BAD_REQUEST:changed'}, artifacts=evidence['attachments'])
    result = tasks.run_configured_outcome_task(cfg, path, request, artifacts=evidence['attachments'])
    assert result['outcome_result']['status'] == 'FAILED' and result['outcome_result']['provider_call_id']
    assert tasks.run_configured_outcome_task(cfg, path, request)['status'] == 'ALREADY_COMMITTED'
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(path) as primary, connect(Path(restored['target'])) as candidate:
        assert registry_state_fingerprint(primary) == registry_state_fingerprint(candidate)


@pytest.mark.parametrize('interruption', ['receipt', 'prepared'])
def test_worker_terminal_provider_outcome_resumes_without_repeated_call(tmp_path, monkeypatch, interruption):
    from action_tracker.localization.registry.repository import LocalizationRegistry
    from action_tracker.localization.resolver import TranslationResolver
    from action_tracker.localization.worker import TranslationQueueWorker
    path, manager, cfg, source = setup_committed_ingest(tmp_path)
    tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
    claim = {'source_run_id':source['source_run_id'], 'source_commit_id':source['source_commit_id'],
             'ingest_task_id':'ingest', 'worker_id':'workflow-v2:fixture', 'limit':1}
    items = tasks.run_configured_claim_task(cfg, path, 'claim', claim)['claimed']
    class FailedProvider(FakeTranslationProvider):
        def __init__(self):
            super().__init__()
            self.calls = 0
        def translate(self, request):
            self.calls += 1
            raise ProviderError('BAD_REQUEST', 'invalid', retryable=False, provider='fake', model='fixture', request_hash='req')
    provider = FailedProvider()
    registry = LocalizationRegistry(path, role='PRIMARY')
    resolver = TranslationResolver(db_path=path, registry=registry, provider=provider)
    worker = TranslationQueueWorker(registry, resolver)
    def factory(item, phase):
        return provider_attempt_for_claim(cfg, path, provider, claim_task_id='claim', queue_id=item['queue_id'],
                                          phase=phase, attempt_number=1)
    def outcome_sink(*, item, error, attempt):
        evidence = attempt.export_evidence()
        intent_hash = next(digest for digest, path_ in evidence['attachments'].items() if path_.name == 'intent.json')
        result_hash = next(digest for digest, path_ in evidence['attachments'].items() if path_.name == 'result.json')
        request = {'item':item, 'claim_task_id':'claim', 'worker_id':claim['worker_id'], 'action':'FAIL',
                   'retry':False, 'error':f'{error.code}:{error}', 'cause':'PROVIDER_TERMINAL',
                   'provider_intent_sha256':intent_hash, 'provider_result_sha256':result_hash}
        return tasks.run_configured_outcome_task(cfg, path, request, artifacts=evidence['attachments'])
    def outcome_reconcile(item):
        return tasks.reconcile_configured_outcome(cfg, path, claim_task_id='claim', item=item)
    def candidate_sink(**kwargs):
        pytest.fail('terminal provider failure must not produce a candidate')
    def candidate_reconcile(item):
        return tasks.reconcile_configured_candidate(cfg, path, claim_task_id='claim', item=item)
    if interruption == 'receipt':
        publish = tasks._publish_json
        def fail_receipt(path, value):
            if path.name == 'registry_committed.json':
                raise OSError('injected interruption')
            return publish(path, value)
        monkeypatch.setattr(tasks, '_publish_json', fail_receipt)
        expected_error = 'QUEUE_OUTCOME_RECEIPT_PENDING'
    else:
        stage = BatchStagingManager.stage
        def interrupted(self, **kwargs):
            result = stage(self, **kwargs)
            if kwargs.get('batch_id') == tasks.outcome_task_id('claim', items[0]['queue_id']):
                raise RuntimeError('injected prepared interruption')
            return result
        monkeypatch.setattr(BatchStagingManager, 'stage', interrupted)
        expected_error = 'QUEUE_OUTCOME_STAGING_FAILED'
    options = {'limit':1, 'worker_id':claim['worker_id'], 'run_id':claim['source_run_id'], 'preclaimed':items,
               'attempt_factory':factory, 'candidate_sink':candidate_sink, 'candidate_reconcile':candidate_reconcile,
               'outcome_sink':outcome_sink, 'outcome_reconcile':outcome_reconcile}
    with pytest.raises(StorageError, match=expected_error):
        worker.process_once(**options)
    if interruption == 'receipt':
        monkeypatch.setattr(tasks, '_publish_json', publish)
    else:
        monkeypatch.setattr(BatchStagingManager, 'stage', stage)
    assert worker.process_once(**options).failed == 1
    assert provider.calls == 1
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(path) as primary, connect(Path(restored['target'])) as candidate:
        assert registry_state_fingerprint(primary) == registry_state_fingerprint(candidate)
    resolver.close()


def test_qa_rejection_recomputed_and_replayed_with_source_evidence(tmp_path, monkeypatch):
    from action_tracker.localization.engine import LocalizationEngine
    from action_tracker.localization.knowledge import KnowledgeLoader
    from action_tracker.operations.candidate_qa_evidence import evaluate_candidate
    from action_tracker.operations.knowledge_snapshot_evidence import capture_knowledge_snapshot
    path, manager, cfg, source = setup_committed_ingest(tmp_path)
    tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
    claim = {'source_run_id':source['source_run_id'], 'source_commit_id':source['source_commit_id'],
             'ingest_task_id':'ingest', 'worker_id':'workflow-v2:fixture', 'limit':1}
    item = tasks.run_configured_claim_task(cfg, path, 'claim', claim)['claimed'][0]
    directory = tmp_path / 'dictionary'
    directory.mkdir()
    (directory / 'custom.csv').write_text('source,target\nProducto,商品\n', encoding='utf8')
    cfg['paths']['dictionary'] = str(directory)
    snapshot = capture_knowledge_snapshot(directory)
    provider = FakeTranslationProvider(mapping={item['requested_fields']:'商品12345'})
    attempt = provider_attempt_for_claim(cfg, path, provider, claim_task_id='claim', queue_id=item['queue_id'],
        phase='initial', attempt_number=1, knowledge_sha256=snapshot['knowledge_sha256'])
    field = item['requested_fields']
    source_key = {'name':'name_es', 'cat1':'cat1_es', 'cat2':'cat2_es', 'spec':'spec_es',
                  'description':'desc_es', 'details':'details_es'}[field]
    raw_request = TranslationRequest(sku=item['official_sku'], fields={field:source['records'][0][source_key]},
                                     requested_fields=(field,), source_hash=item['source_hash'])
    response = attempt.translate(raw_request)
    attempt_evidence = attempt.export_evidence()
    intent_hash = next(d for d,p in attempt_evidence['attachments'].items() if p.name == 'intent.json')
    result_hash = next(d for d,p in attempt_evidence['attachments'].items() if p.name == 'result.json')
    artifacts = {**attempt_evidence['attachments'], **snapshot['attachments']}
    metadata = {key:snapshot[key] for key in ('format','source_directory','files','knowledge_sha256')}
    candidate = {'item':item, 'claim_task_id':'claim', 'worker_id':claim['worker_id'], 'target':'商品12345',
                 'knowledge':snapshot['knowledge'], 'knowledge_snapshot':metadata,
                 'policy_version':'CHINESE_LOCALIZATION_STANDARD_V1', 'terminology':[],
                 'provider':{'provider':response.provider, 'model':response.model, 'is_external':True,
                             'request_hash':response.request_hash, 'response_hash':response.response_hash,
                             'request_id':response.request_id, 'usage':dict(response.usage)},
                 'provider_intent_sha256':intent_hash, 'provider_result_sha256':result_hash}
    engine = LocalizationEngine(knowledge=KnowledgeLoader(directory).load())
    checked = evaluate_candidate(engine, source['records'][0], field, candidate['target'])
    blocking = [f for f in checked['qa']['findings'] if str(f.get('severity') or '').upper() in {'BLOCKER','ERROR'}]
    assert blocking
    error = ';'.join(str(f.get('rule_id') or 'QA_FAILURE') for f in blocking)[:1000]
    request = {'item':item, 'claim_task_id':'claim', 'worker_id':claim['worker_id'], 'cause':'QA_REJECTION',
               'candidate_request':candidate, 'action':'BLOCK', 'retry':False, 'error':error}
    with pytest.raises(StorageError, match='QA_EVIDENCE_INVALID'):
        tasks.run_configured_qa_outcome(cfg, path, {**request, 'error':'wrong'}, engine=engine, attempt=attempt)
    stage = BatchStagingManager.stage
    def interrupted(self, **kwargs):
        result = stage(self, **kwargs)
        if kwargs.get('batch_id') == tasks.outcome_task_id('claim', item['queue_id']):
            raise RuntimeError('injected prepared interruption')
        return result
    monkeypatch.setattr(BatchStagingManager, 'stage', interrupted)
    with pytest.raises(RuntimeError, match='prepared interruption'):
        tasks.run_configured_qa_outcome(cfg, path, request, engine=engine, attempt=attempt)
    monkeypatch.setattr(BatchStagingManager, 'stage', stage)
    result = tasks.reconcile_configured_outcome(cfg, path, claim_task_id='claim', item=item)
    assert result['outcome_result']['status'] == 'BLOCKED'
    assert tasks.run_configured_qa_outcome(cfg, path, request, engine=engine, attempt=attempt)['status'] == 'ALREADY_COMMITTED'
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(path) as primary, connect(Path(restored['target'])) as target:
        assert registry_state_fingerprint(primary) == registry_state_fingerprint(target)


def test_worker_stages_qa_rejection_after_repair_and_replays(tmp_path):
    from action_tracker.localization.engine import LocalizationEngine
    from action_tracker.localization.knowledge import KnowledgeLoader
    from action_tracker.localization.registry.repository import LocalizationRegistry
    from action_tracker.localization.resolver import TranslationResolver
    from action_tracker.localization.worker import TranslationQueueWorker
    from action_tracker.operations.knowledge_snapshot_evidence import capture_configured_runtime_knowledge
    path, manager, cfg, source = setup_committed_ingest(tmp_path)
    tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
    claim = {'source_run_id':source['source_run_id'], 'source_commit_id':source['source_commit_id'],
             'ingest_task_id':'ingest', 'worker_id':'workflow-v2:fixture', 'limit':1}
    items = tasks.run_configured_claim_task(cfg, path, 'claim', claim)['claimed']
    directory = tmp_path / 'dictionary'
    directory.mkdir()
    (directory / 'custom.csv').write_text('source,target\nProducto,商品\n', encoding='utf8')
    cfg['paths']['dictionary'] = str(directory)
    engine = LocalizationEngine(knowledge=KnowledgeLoader(directory).load())
    snapshot = capture_configured_runtime_knowledge(cfg, engine)
    provider = FakeTranslationProvider(mapping={'name':'商品12345'}, provider='qwen_mt', model='fixture')
    registry = LocalizationRegistry(path, role='PRIMARY')
    resolver = TranslationResolver(db_path=path, registry=registry, provider=provider, engine=engine)
    worker = TranslationQueueWorker(registry, resolver)
    def factory(item, phase):
        return provider_attempt_for_claim(cfg, path, provider, claim_task_id='claim', queue_id=item['queue_id'],
            phase=phase, attempt_number=1, knowledge_sha256=snapshot['knowledge_sha256'])
    def outcome_sink(*, item, cause, action, error, retry, target, terminology, provider, attempt):
        candidate = {'item':item, 'claim_task_id':'claim', 'worker_id':claim['worker_id'],
                     'target':target, 'terminology':terminology, 'provider':provider}
        request = {'item':item, 'claim_task_id':'claim', 'worker_id':claim['worker_id'], 'cause':cause,
                   'action':action, 'error':error, 'retry':retry, 'candidate_request':candidate}
        return tasks.run_configured_qa_outcome(cfg, path, request, engine=engine, attempt=attempt)
    result = worker.process_once(limit=1, worker_id=claim['worker_id'], run_id=claim['source_run_id'],
        preclaimed=items, attempt_factory=factory, candidate_sink=lambda **kw:pytest.fail('unexpected candidate'),
        candidate_reconcile=lambda item:tasks.reconcile_configured_candidate(cfg, path, claim_task_id='claim', item=item),
        outcome_sink=outcome_sink,
        outcome_reconcile=lambda item:tasks.reconcile_configured_outcome(cfg, path, claim_task_id='claim', item=item))
    assert result.blocked == 1
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(path) as primary, connect(Path(restored['target'])) as target:
        assert registry_state_fingerprint(primary) == registry_state_fingerprint(target)
    resolver.close()
