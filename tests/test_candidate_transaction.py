"""CI_SAFE: factual QA and candidate/queue mutations are transactional."""
import pytest

from action_tracker.database.connection import connect
from action_tracker.localization.engine import LocalizationEngine
from action_tracker.localization.knowledge import KnowledgeLoader
from action_tracker.localization.registry.repository import LocalizationRegistry
from action_tracker.operations import registry_approval_batch as tasks
from action_tracker.operations.candidate_transaction import commit_candidate_in_transaction
from action_tracker.operations.registry_state_fingerprint import registry_state_fingerprint
from action_tracker.operations.storage_foundation import StorageError
from test_registry_ingest_checkpoint import setup_committed_ingest
from action_tracker.operations.batch_staging import BatchStagingManager
from action_tracker.operations.batch_recovery import BatchRecovery
from action_tracker.operations.backup_restore import BackupRestoreManager
from action_tracker.operations.provider_attempt_evidence import provider_attempt_for_claim
from action_tracker.operations.knowledge_snapshot_evidence import capture_knowledge_snapshot, capture_configured_runtime_knowledge
from action_tracker.localization.providers.base import FakeTranslationProvider, TranslationRequest
from pathlib import Path


def setup_claim(tmp_path):
    path, manager, cfg, source = setup_committed_ingest(tmp_path)
    tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
    claim = {'source_run_id':source['source_run_id'], 'source_commit_id':source['source_commit_id'],
             'ingest_task_id':'ingest', 'worker_id':'workflow-v2:fixture', 'limit':1}
    item = tasks.run_configured_claim_task(cfg, path, 'claim', claim)['claimed'][0]
    return path, item, claim['worker_id']


def test_candidate_qa_revision_and_queue_commit_together_without_approval(tmp_path):
    path, item, worker = setup_claim(tmp_path)
    registry = LocalizationRegistry(path, role='PRIMARY')
    with connect(path) as db:
        before = registry_state_fingerprint(db)
        before_zh = db.execute("SELECT name FROM product_localizations WHERE official_sku=? AND language='zh'", (item['official_sku'],)).fetchone()
        db.execute('BEGIN IMMEDIATE')
        result = commit_candidate_in_transaction(db, registry, LocalizationEngine(), item=item, worker_id=worker,
            target='商品', provider={'provider':'fixture', 'model':'fixture', 'is_external':False})
        assert db.execute('SELECT review_status FROM translation_revisions WHERE revision_id=?', (result['revision_id'],)).fetchone()[0] == 'PENDING'
        assert db.execute('SELECT status FROM translation_queue WHERE queue_id=?', (item['queue_id'],)).fetchone()[0] == 'COMPLETED'
        db.rollback()
        assert registry_state_fingerprint(db) == before
        assert db.execute("SELECT name FROM product_localizations WHERE official_sku=? AND language='zh'", (item['official_sku'],)).fetchone() == before_zh
    registry.close()


def test_candidate_refuses_wrong_lease(tmp_path):
    path, item, worker = setup_claim(tmp_path)
    registry = LocalizationRegistry(path, role='PRIMARY')
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        with pytest.raises(StorageError, match='QUEUE_CHANGED'):
            commit_candidate_in_transaction(db, registry, LocalizationEngine(), item=item, worker_id='other',
                target='商品', provider={'provider':'fixture', 'model':'fixture'})
        db.rollback()
    registry.close()


def test_staged_local_candidate_requires_knowledge_proof_and_keeps_queue_claimed(tmp_path):
    path, manager, cfg, source = setup_committed_ingest(tmp_path)
    tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
    claim = {'source_run_id':source['source_run_id'], 'source_commit_id':source['source_commit_id'],
             'ingest_task_id':'ingest', 'worker_id':'workflow-v2:fixture', 'limit':1}
    item = tasks.run_configured_claim_task(cfg, path, 'claim', claim)['claimed'][0]
    candidate = {'item':item, 'worker_id':claim['worker_id'], 'claim_task_id':'claim', 'target':'商品12345',
                 'knowledge':{}, 'policy_version':'CHINESE_LOCALIZATION_STANDARD_V1', 'terminology':[],
                 'provider':{'provider':'fixture', 'model':'fixture', 'is_external':False}}
    with pytest.raises(StorageError, match='LOCAL_RESOLUTION_KNOWLEDGE_REQUIRED'):
        tasks.apply_approval_task(manager, 'bad-qa', [], actor='service:workflow-v2-candidate', candidate_request=candidate)
    with connect(path) as db:
        assert db.execute('SELECT status FROM translation_queue WHERE queue_id=?', (item['queue_id'],)).fetchone()[0] == 'CLAIMED'


@pytest.mark.parametrize('interruption', ['receipt', 'prepared'])
def test_staged_candidate_rechecks_qa_and_recovers_with_provider_evidence(tmp_path, monkeypatch, interruption):
    path, manager, cfg, source = setup_committed_ingest(tmp_path)
    tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
    claim = {'source_run_id':source['source_run_id'], 'source_commit_id':source['source_commit_id'],
             'ingest_task_id':'ingest', 'worker_id':'workflow-v2:fixture', 'limit':1}
    item = tasks.run_configured_claim_task(cfg, path, 'claim', claim)['claimed'][0]
    field = item['requested_fields']
    source_key = {'name':'name_es', 'cat1':'cat1_es', 'cat2':'cat2_es', 'spec':'spec_es',
                  'description':'desc_es', 'details':'details_es'}[field]
    dictionary = tmp_path / 'dictionary'
    dictionary.mkdir()
    (dictionary / 'custom.csv').write_text('source,target\nProducto,商品\n', encoding='utf8')
    cfg['paths']['dictionary'] = str(dictionary)
    runtime_engine = LocalizationEngine(knowledge=KnowledgeLoader(dictionary).load())
    snapshot = capture_knowledge_snapshot(dictionary)
    provider = FakeTranslationProvider(mapping={field:'商品'})
    attempt = provider_attempt_for_claim(cfg, path, provider, claim_task_id='claim',
        queue_id=item['queue_id'], phase='initial', attempt_number=1, knowledge_sha256=snapshot['knowledge_sha256'])
    request = TranslationRequest(sku=item['official_sku'], fields={field:source['records'][0][source_key]},
                                 requested_fields=(field,), source_hash=item['source_hash'])
    response = attempt.translate(request)
    evidence = attempt.export_evidence()
    intent_hash = next(digest for digest, path_ in evidence['attachments'].items() if path_.name == 'intent.json')
    result_hash = next(digest for digest, path_ in evidence['attachments'].items() if path_.name == 'result.json')
    snapshot_meta = {key:snapshot[key] for key in ('format','source_directory','files','knowledge_sha256')}
    artifacts = {**evidence['attachments'], **snapshot['attachments']}
    candidate = {'item':item, 'worker_id':claim['worker_id'], 'claim_task_id':'claim', 'target':'商品',
                 'knowledge':snapshot['knowledge'], 'knowledge_snapshot':snapshot_meta,
                 'policy_version':'CHINESE_LOCALIZATION_STANDARD_V1', 'terminology':[],
                 'provider':{'provider':response.provider, 'model':response.model, 'is_external':True,
                             'request_hash':response.request_hash, 'response_hash':response.response_hash,
                             'request_id':response.request_id, 'usage':dict(response.usage)},
                 'provider_intent_sha256':intent_hash, 'provider_result_sha256':result_hash}
    with pytest.raises(StorageError, match='PROVIDER_EVIDENCE_INVALID'):
        tasks.apply_approval_task(manager, 'bad-provider', [], actor='service:workflow-v2-candidate',
            candidate_request={**candidate, 'provider':{**candidate['provider'], 'response_hash':'changed'}},
            task_artifacts=artifacts)
    with pytest.raises(StorageError, match='CANDIDATE_TARGET_EVIDENCE_MISMATCH'):
        tasks.apply_approval_task(manager, 'bad-qa', [], actor='service:workflow-v2-candidate',
            candidate_request={**candidate, 'target':'商品12345'}, task_artifacts=artifacts)
    with pytest.raises(StorageError, match='KNOWLEDGE_SNAPSHOT_MISMATCH'):
        tasks.apply_approval_task(manager, 'bad-knowledge', [], actor='service:workflow-v2-candidate',
            candidate_request={**candidate, 'knowledge':{}}, task_artifacts=artifacts)
    if interruption == 'receipt':
        publish = tasks._publish_json
        def fail_receipt(path, value):
            if path.name == 'registry_committed.json':
                raise OSError('injected interruption')
            return publish(path, value)
        monkeypatch.setattr(tasks, '_publish_json', fail_receipt)
        staged = tasks.run_configured_candidate_task(cfg, path, 'candidate', candidate, engine=runtime_engine, attempt=attempt)
        assert staged['status'] == 'COMMITTED_RECEIPT_PENDING'
        monkeypatch.setattr(tasks, '_publish_json', publish)
    else:
        stage = BatchStagingManager.stage
        def interrupted(self, **kwargs):
            result = stage(self, **kwargs)
            if kwargs.get('batch_id') == 'candidate':
                raise RuntimeError('injected prepared interruption')
            return result
        monkeypatch.setattr(BatchStagingManager, 'stage', interrupted)
        with pytest.raises(RuntimeError, match='prepared interruption'):
            tasks.run_configured_candidate_task(cfg, path, 'candidate', candidate, engine=runtime_engine, attempt=attempt)
        monkeypatch.setattr(BatchStagingManager, 'stage', stage)
        with connect(path) as db:
            priority = db.execute('SELECT priority FROM translation_queue WHERE queue_id=?', (item['queue_id'],)).fetchone()[0]
            db.execute("UPDATE translation_queue SET priority='HIGH' WHERE queue_id=?", (item['queue_id'],))
        if priority != 'HIGH':
            with pytest.raises(StorageError, match='PREPARED_BASELINE_CHANGED'):
                tasks.resume_prepared_candidate(manager, 'candidate')
        with connect(path) as db:
            db.execute('UPDATE translation_queue SET priority=? WHERE queue_id=?', (priority, item['queue_id']))
        staged = tasks.resume_prepared_candidate(manager, 'candidate')
        assert staged['status'] == 'COMMITTED'
    revision = staged['candidate_result']['revision_id']
    resumed = tasks.run_configured_candidate_task(cfg, path, 'candidate', candidate, engine=runtime_engine, attempt=attempt)
    assert resumed['status'] == 'ALREADY_COMMITTED'
    assert resumed['candidate_result']['revision_id'] == revision
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(path) as primary, connect(Path(restored['target'])) as candidate_db:
        assert registry_state_fingerprint(primary) == registry_state_fingerprint(candidate_db)
        assert candidate_db.execute('SELECT review_status FROM translation_revisions WHERE revision_id=?', (revision,)).fetchone()[0] == 'PENDING'
    restore_root = tmp_path / 'tampered-restore'
    other = Path(BackupRestoreManager(manager, restore_root).restore('other.sqlite3')['target'])
    tasks_stage = BatchStagingManager(manager.root / 'registry_tasks')
    for task in ('ingest', 'claim'):
        tasks.restore_approval_task(other, tasks_stage, task, primary=path, restore_root=restore_root)
    with connect(other) as db:
        db.execute("UPDATE product_localizations SET name='modified source' WHERE official_sku=? AND language='es'", (item['official_sku'],))
    with pytest.raises(StorageError, match='CANDIDATE_RESTORED_SOURCE_CHANGED'):
        tasks.restore_approval_task(other, tasks_stage, 'candidate', primary=path, restore_root=restore_root)
    with connect(other) as db:
        assert db.execute('SELECT 1 FROM translation_revisions WHERE revision_id=?', (revision,)).fetchone() is None


@pytest.mark.parametrize('interruption', ['receipt', 'prepared'])
def test_worker_fake_provider_stages_candidate_and_replays(tmp_path, monkeypatch, interruption):
    from action_tracker.localization.resolver import TranslationResolver
    from action_tracker.localization.worker import TranslationQueueWorker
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
    registry = LocalizationRegistry(path, role='PRIMARY')
    class CountingProvider(FakeTranslationProvider):
        def __init__(self):
            super().__init__(mapping={'name':'商品'})
            self.calls = 0
        def translate(self, request):
            self.calls += 1
            return super().translate(request)
    provider = CountingProvider()
    resolver = TranslationResolver(db_path=path, registry=registry, provider=provider, engine=engine)
    worker = TranslationQueueWorker(registry, resolver)
    def factory(item, phase):
        return provider_attempt_for_claim(cfg, path, provider, claim_task_id='claim', queue_id=item['queue_id'],
            phase=phase, attempt_number=1, knowledge_sha256=snapshot['knowledge_sha256'])
    def sink(*, item, target, terminology, provider, attempt):
        req = {'item':item, 'worker_id':claim['worker_id'], 'claim_task_id':'claim',
               'target':target, 'terminology':terminology, 'provider':provider}
        task_id = tasks.candidate_task_id('claim', item['queue_id'])
        result = tasks.run_configured_candidate_task(cfg, path, task_id, req, engine=engine, attempt=attempt)
        if result['status'] == 'COMMITTED_RECEIPT_PENDING':
            raise StorageError('CANDIDATE_RECEIPT_PENDING')
    def reconcile(item):
        return tasks.reconcile_configured_candidate(cfg, path, claim_task_id='claim', item=item)
    if interruption == 'receipt':
        publish = tasks._publish_json
        def fail_receipt(path, value):
            if path.name == 'registry_committed.json':
                raise OSError('injected interruption')
            return publish(path, value)
        monkeypatch.setattr(tasks, '_publish_json', fail_receipt)
        expected_error = 'CANDIDATE_RECEIPT_PENDING'
    else:
        stage = BatchStagingManager.stage
        def interrupted(self, **kwargs):
            result = stage(self, **kwargs)
            if kwargs.get('batch_id') == tasks.candidate_task_id('claim', items[0]['queue_id']):
                raise RuntimeError('injected prepared interruption')
            return result
        monkeypatch.setattr(BatchStagingManager, 'stage', interrupted)
        expected_error = 'CANDIDATE_STAGING_FAILED'
    with pytest.raises(StorageError, match=expected_error):
        worker.process_once(limit=1, worker_id=claim['worker_id'], run_id=claim['source_run_id'],
                            preclaimed=items, attempt_factory=factory, candidate_sink=sink, candidate_reconcile=reconcile)
    assert provider.calls == 1
    if interruption == 'receipt':
        monkeypatch.setattr(tasks, '_publish_json', publish)
    else:
        monkeypatch.setattr(BatchStagingManager, 'stage', stage)
    result = worker.process_once(limit=1, worker_id=claim['worker_id'], run_id=claim['source_run_id'],
                                 preclaimed=items, attempt_factory=factory, candidate_sink=sink, candidate_reconcile=reconcile)
    assert result.completed == 1
    assert provider.calls == 1
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(path) as primary, connect(Path(restored['target'])) as candidate_db:
        assert registry_state_fingerprint(primary) == registry_state_fingerprint(candidate_db)
        assert candidate_db.execute('SELECT status FROM translation_queue WHERE queue_id=?', (items[0]['queue_id'],)).fetchone()[0] == 'COMPLETED'
    resolver.close()


def test_worker_repair_attempt_is_replayed_without_provider_io(tmp_path):
    from action_tracker.localization.resolver import TranslationResolver
    from action_tracker.localization.worker import TranslationQueueWorker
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
    registry = LocalizationRegistry(path, role='PRIMARY')
    class RepairProvider(FakeTranslationProvider):
        def __init__(self):
            super().__init__(provider='qwen_mt', model='fixture')
            self.calls = 0
        def translate(self, request):
            self.calls += 1
            self.mapping = {'name':'商品12345' if self.calls == 1 else '商品'}
            return super().translate(request)
    provider = RepairProvider()
    resolver = TranslationResolver(db_path=path, registry=registry, provider=provider, engine=engine)
    worker = TranslationQueueWorker(registry, resolver)
    def factory(item, phase):
        return provider_attempt_for_claim(cfg, path, provider, claim_task_id='claim', queue_id=item['queue_id'],
            phase=phase, attempt_number=1, knowledge_sha256=snapshot['knowledge_sha256'])
    def sink(*, item, target, terminology, provider, attempt):
        req = {'item':item, 'worker_id':claim['worker_id'], 'claim_task_id':'claim',
               'target':target, 'terminology':terminology, 'provider':provider}
        result = tasks.run_configured_candidate_task(cfg, path, tasks.candidate_task_id('claim', item['queue_id']),
                                                     req, engine=engine, attempt=attempt)
        if result['status'] == 'COMMITTED_RECEIPT_PENDING':
            raise StorageError('CANDIDATE_RECEIPT_PENDING')
    result = worker.process_once(limit=1, worker_id=claim['worker_id'], run_id=claim['source_run_id'],
        preclaimed=items, attempt_factory=factory, candidate_sink=sink,
        candidate_reconcile=lambda item:tasks.reconcile_configured_candidate(cfg, path, claim_task_id='claim', item=item))
    assert result.completed == 1 and provider.calls == 2
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    assert provider.calls == 2
    with connect(path) as primary, connect(Path(restored['target'])) as candidate_db:
        assert registry_state_fingerprint(primary) == registry_state_fingerprint(candidate_db)
    resolver.close()
