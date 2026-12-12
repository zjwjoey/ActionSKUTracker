"""CI_SAFE: isolated fake-provider batch coordination and recovery."""
from pathlib import Path
from datetime import date

import pytest

from action_tracker.database.connection import connect
from action_tracker.database.integration import build_daily_bundle, commit_daily_bundle
from action_tracker.database.storage_ledger import initialize_storage_ledger
from action_tracker.localization.engine import LocalizationEngine
from action_tracker.localization.knowledge import KnowledgeLoader
from action_tracker.localization.hashes import value_hash
from action_tracker.localization.providers.base import FakeTranslationProvider, ProviderError
from action_tracker.localization.registry.repository import LocalizationRegistry
from action_tracker.localization.resolver import TranslationResolver
from action_tracker.localization.worker import TranslationQueueWorker
from action_tracker.operations import registry_approval_batch as tasks
from action_tracker.operations.backup_restore import BackupRestoreManager
from action_tracker.operations.backup_manager import BackupManager
from action_tracker.operations.batch_recovery import BatchRecovery
from action_tracker.operations.batch_staging import BatchStagingManager
from action_tracker.operations.candidate_batch_worker import process_claimed_provider_batch
from action_tracker.operations.registry_state_fingerprint import registry_state_fingerprint
from action_tracker.operations.registry import committed_registry_records
from action_tracker.operations.storage_foundation import StorageError
from test_registry_ingest_checkpoint import setup_committed_ingest
from test_database_integration import _cfg, _quality_report, _status


def three_item_claim(tmp_path, *, seed_local=False, mixed=False, preclaim=True):
    cfg = _cfg(tmp_path, mode='SQLITE_PRIMARY')
    run_id = 'three-product-daily'
    quality = _quality_report(cfg, run_id, sitemap_unique=3, listing_unique=3, current_valid=3)
    records = {sku:{'sku':sku, 'canonical_id':f'ACT{int(sku):07d}', 'name_es':'Producto',
                    'current_price':2.5, 'status':'CURRENT'} for sku in ('1001','1002','1003')}
    if mixed:
        records['1003']['name_es'] = 'Artículo'
    statuses = {sku:_status(sku, 'ACTIVE') for sku in records}
    known = {sku:{'official_sku':sku, 'canonical_id':rec['canonical_id'], 'last_status':'ACTIVE'}
             for sku, rec in records.items()}
    bundle = build_daily_bundle(run_id=run_id, observation_date='2026-08-30', qa_state='PASS',
        today_records=records, baseline=records, statuses=statuses, known=known,
        transition={'known':known, 'offline':[]}, today_set=set(records), observation_complete=True,
        price_events=[], event_events=[], review_rows=[], run_record=quality, snapshot_path=None)
    head = commit_daily_bundle(cfg, bundle)
    path = cfg['storage']['db_path']
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        initialize_storage_ledger(db)
        if seed_local:
            directory = tmp_path / 'dictionary'
            directory.mkdir()
            (directory / 'custom.csv').write_text('source,target\nProducto,商品\n', encoding='utf8')
            cfg['paths']['dictionary'] = str(directory)
            plan = LocalizationEngine(knowledge=KnowledgeLoader(directory).load()).resolve(records['1001'])
            db.execute('''INSERT INTO translation_memory_entries(tm_id,source_language,target_language,source_text,
                          target_text,source_hash,field_name,family_id,context_key,approval_status,created_at)
                          VALUES(?,?,?,?,?,?,?,?,?,?,?)''', ('tm-1','es','zh','Producto','商品',value_hash('Producto'),
                          'name',plan.context.family_id,plan.context.context_key,'APPROVED','2026-01-01'))
    manager = BackupManager(path, tmp_path / 'archive', reserve_bytes=0)
    manager.run(date(2026,8,30))
    source = {'source_ready':True, 'source_commit_id':head, 'fact_commit_id':head, 'source_run_id':run_id,
              'observed_at':'2026-08-30', 'records':committed_registry_records(cfg, source_run_id=run_id,
                    fact_commit_id=head, business_date='2026-08-30')}
    cfg['sqlite_backup_v1'] = {'enabled':True, 'source_db':str(path), 'archive_root':str(manager.root),
                                'exact_daily_replay':True, 'reserve_bytes':0}
    tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
    claim = {'source_run_id':run_id, 'source_commit_id':head, 'ingest_task_id':'ingest',
             'worker_id':'workflow-v2:fixture', 'limit':3}
    if preclaim:
        assert len(tasks.run_configured_claim_task(cfg, path, 'claim', claim)['claimed']) == 3
    return cfg, path, manager, claim


def test_mixed_local_and_provider_candidates_share_recoverable_batch(tmp_path):
    cfg, path, manager, claim = three_item_claim(tmp_path, seed_local=True, mixed=True)
    engine = LocalizationEngine(knowledge=KnowledgeLoader(cfg['paths']['dictionary']).load())
    class CountingProvider(FakeTranslationProvider):
        def __init__(self):
            super().__init__(mapping={'name':'商品'}, provider='qwen_mt', model='fixture')
            self.calls = []
        def translate(self, request):
            self.calls.append(request.sku)
            return super().translate(request)
    provider = CountingProvider()
    registry = LocalizationRegistry(path, role='PRIMARY')
    resolver = TranslationResolver(db_path=path, registry=registry, provider=provider, engine=engine)
    worker = TranslationQueueWorker(registry, resolver)
    result = process_claimed_provider_batch(cfg, path, claim_task_id='claim', claim=claim, worker=worker)
    assert result.completed == 3 and provider.calls == ['1003']
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(path) as original, connect(Path(restored['target'])) as replayed:
        assert registry_state_fingerprint(original) == registry_state_fingerprint(replayed)
    resolver.close()


@pytest.mark.parametrize('interruption', ['none', 'prepared'])
def test_local_memory_candidates_restore_without_provider(tmp_path, monkeypatch, interruption):
    cfg, path, manager, claim = three_item_claim(tmp_path, seed_local=True)
    engine = LocalizationEngine(knowledge=KnowledgeLoader(cfg['paths']['dictionary']).load())
    class NoProvider(FakeTranslationProvider):
        def translate(self, request):
            pytest.fail('local translation memory should not invoke provider')
    registry = LocalizationRegistry(path, role='PRIMARY')
    resolver = TranslationResolver(db_path=path, registry=registry, provider=NoProvider(), engine=engine)
    worker = TranslationQueueWorker(registry, resolver)
    if interruption == 'prepared':
        stage = BatchStagingManager.stage
        def interrupted(self, **kwargs):
            result = stage(self, **kwargs)
            if kwargs.get('batch_id') == tasks.candidate_batch_task_id('claim'):
                raise RuntimeError('prepared interruption')
            return result
        monkeypatch.setattr(BatchStagingManager, 'stage', interrupted)
        with pytest.raises(RuntimeError, match='prepared interruption'):
            process_claimed_provider_batch(cfg, path, claim_task_id='claim', claim=claim, worker=worker)
        monkeypatch.setattr(BatchStagingManager, 'stage', stage)
    result = process_claimed_provider_batch(cfg, path, claim_task_id='claim', claim=claim, worker=worker)
    assert result.completed == 3
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(path) as original, connect(Path(restored['target'])) as replayed:
        assert registry_state_fingerprint(original) == registry_state_fingerprint(replayed)
    resolver.close()


def test_real_worker_commits_three_candidates_as_one_recoverable_batch(tmp_path, monkeypatch):
    cfg, path, manager, claim = three_item_claim(tmp_path)
    directory = tmp_path / 'dictionary'
    directory.mkdir()
    (directory / 'custom.csv').write_text('source,target\nProducto,商品\n', encoding='utf8')
    cfg['paths']['dictionary'] = str(directory)
    engine = LocalizationEngine(knowledge=KnowledgeLoader(directory).load())
    provider = FakeTranslationProvider(mapping={'name':'商品'}, provider='qwen_mt', model='fixture')
    registry = LocalizationRegistry(path, role='PRIMARY')
    resolver = TranslationResolver(db_path=path, registry=registry, provider=provider, engine=engine)
    worker = TranslationQueueWorker(registry, resolver)
    verified = []
    verify = BackupManager.verify
    def counted(self, *args, **kwargs):
        verified.append(1)
        return verify(self, *args, **kwargs)
    monkeypatch.setattr(BackupManager, 'verify', counted)
    result = process_claimed_provider_batch(cfg, path, claim_task_id='claim', claim=claim, worker=worker)
    assert result.completed == 3 and verified == [1]
    batch = tasks.reconcile_configured_candidate_batch(cfg, path, claim_task_id='claim')
    assert len(batch['queue_ids']) == 3
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(path) as original, connect(Path(restored['target'])) as replayed:
        assert registry_state_fingerprint(original) == registry_state_fingerprint(replayed)
    resolver.close()


def test_worker_mixed_terminal_failure_and_success_are_recoverable(tmp_path):
    cfg, path, manager, claim = three_item_claim(tmp_path)
    directory = tmp_path / 'dictionary'
    directory.mkdir()
    (directory / 'custom.csv').write_text('source,target\nProducto,商品\n', encoding='utf8')
    cfg['paths']['dictionary'] = str(directory)
    engine = LocalizationEngine(knowledge=KnowledgeLoader(directory).load())
    class MixedProvider(FakeTranslationProvider):
        def __init__(self):
            super().__init__(mapping={'name':'商品'}, provider='qwen_mt', model='fixture')
            self.calls = []
        def translate(self, request):
            self.calls.append(request.sku)
            if request.sku == '1002':
                raise ProviderError('BAD_REQUEST', 'invalid', retryable=False,
                                    provider='qwen_mt', model='fixture', request_hash='req')
            return super().translate(request)
    provider = MixedProvider()
    registry = LocalizationRegistry(path, role='PRIMARY')
    resolver = TranslationResolver(db_path=path, registry=registry, provider=provider, engine=engine)
    worker = TranslationQueueWorker(registry, resolver)
    result = process_claimed_provider_batch(cfg, path, claim_task_id='claim', claim=claim, worker=worker)
    assert (result.completed, result.failed) == (2, 1)
    again = process_claimed_provider_batch(cfg, path, claim_task_id='claim', claim=claim, worker=worker)
    assert (again.completed, again.failed) == (2, 1) and len(provider.calls) == 3
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(path) as original, connect(Path(restored['target'])) as replayed:
        assert registry_state_fingerprint(original) == registry_state_fingerprint(replayed)
    resolver.close()


def test_worker_rejects_changed_claim_before_provider_call(tmp_path):
    cfg, path, _, claim = three_item_claim(tmp_path)
    provider = FakeTranslationProvider(mapping={'name':'商品'}, provider='qwen_mt', model='fixture')
    registry = LocalizationRegistry(path, role='PRIMARY')
    resolver = TranslationResolver(db_path=path, registry=registry, provider=provider)
    worker = TranslationQueueWorker(registry, resolver)
    with pytest.raises(StorageError, match='CANDIDATE_BATCH_CLAIM_SCOPE_INVALID'):
        process_claimed_provider_batch(cfg, path, claim_task_id='claim', claim={**claim, 'limit':2}, worker=worker)
    with connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM translation_queue WHERE status='CLAIMED'").fetchone()[0] == 3
        assert db.execute('SELECT COUNT(*) FROM translation_revisions').fetchone()[0] == 0
    resolver.close()


def test_unknown_provider_outcome_stops_batch_without_duplicate_requests(tmp_path):
    cfg, path, _, claim = three_item_claim(tmp_path)
    directory = tmp_path / 'dictionary'
    directory.mkdir()
    (directory / 'custom.csv').write_text('source,target\nProducto,商品\n', encoding='utf8')
    cfg['paths']['dictionary'] = str(directory)
    engine = LocalizationEngine(knowledge=KnowledgeLoader(directory).load())
    class UnknownProvider(FakeTranslationProvider):
        def __init__(self):
            super().__init__(mapping={'name':'商品'}, provider='qwen_mt', model='fixture')
            self.calls = []
        def translate(self, request):
            self.calls.append(request.sku)
            if len(self.calls) == 2:
                raise TimeoutError('response unknown')
            return super().translate(request)
    provider = UnknownProvider()
    registry = LocalizationRegistry(path, role='PRIMARY')
    resolver = TranslationResolver(db_path=path, registry=registry, provider=provider, engine=engine)
    worker = TranslationQueueWorker(registry, resolver)
    for _ in range(2):
        with pytest.raises(StorageError, match='PROVIDER_ATTEMPT_OUTCOME_UNKNOWN'):
            process_claimed_provider_batch(cfg, path, claim_task_id='claim', claim=claim, worker=worker)
    assert len(provider.calls) == 2
    with connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM translation_queue WHERE status='CLAIMED'").fetchone()[0] == 3
        assert db.execute('SELECT COUNT(*) FROM translation_revisions').fetchone()[0] == 0
    resolver.close()


@pytest.mark.parametrize('interruption', ['receipt', 'prepared'])
def test_worker_batch_reconciles_without_repeating_provider(tmp_path, monkeypatch, interruption):
    path, manager, cfg, source = setup_committed_ingest(tmp_path)
    tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
    claim = {'source_run_id':source['source_run_id'], 'source_commit_id':source['source_commit_id'],
             'ingest_task_id':'ingest', 'worker_id':'workflow-v2:fixture', 'limit':1}
    tasks.run_configured_claim_task(cfg, path, 'claim', claim)
    directory = tmp_path / 'dictionary'
    directory.mkdir()
    (directory / 'custom.csv').write_text('source,target\nProducto,商品\n', encoding='utf8')
    cfg['paths']['dictionary'] = str(directory)
    engine = LocalizationEngine(knowledge=KnowledgeLoader(directory).load())
    class CountingProvider(FakeTranslationProvider):
        def __init__(self):
            super().__init__(mapping={'name':'商品'}, provider='qwen_mt', model='fixture')
            self.calls = 0
        def translate(self, request):
            self.calls += 1
            return super().translate(request)
    provider = CountingProvider()
    registry = LocalizationRegistry(path, role='PRIMARY')
    resolver = TranslationResolver(db_path=path, registry=registry, provider=provider, engine=engine)
    worker = TranslationQueueWorker(registry, resolver)
    if interruption == 'receipt':
        publish = tasks._publish_json
        def fail_receipt(file, value):
            if file.name == 'registry_committed.json':
                raise OSError('injected receipt interruption')
            return publish(file, value)
        monkeypatch.setattr(tasks, '_publish_json', fail_receipt)
        expected = 'CANDIDATE_BATCH_RECEIPT_PENDING'
    else:
        stage = BatchStagingManager.stage
        def interrupted(self, **kwargs):
            result = stage(self, **kwargs)
            if kwargs.get('batch_id') == tasks.candidate_batch_task_id('claim'):
                raise RuntimeError('injected prepared interruption')
            return result
        monkeypatch.setattr(BatchStagingManager, 'stage', interrupted)
        expected = 'injected prepared interruption'
    with pytest.raises((StorageError, RuntimeError), match=expected):
        process_claimed_provider_batch(cfg, path, claim_task_id='claim', claim=claim, worker=worker)
    if interruption == 'receipt':
        monkeypatch.setattr(tasks, '_publish_json', publish)
    else:
        monkeypatch.setattr(BatchStagingManager, 'stage', stage)
    assert process_claimed_provider_batch(cfg, path, claim_task_id='claim', claim=claim, worker=worker).completed == 1
    assert provider.calls == 1
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(path) as original, connect(Path(restored['target'])) as replayed:
        assert registry_state_fingerprint(original) == registry_state_fingerprint(replayed)
    resolver.close()
