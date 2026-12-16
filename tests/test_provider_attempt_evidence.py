"""CI_SAFE: interrupted attempts must not silently call the provider twice."""
from dataclasses import replace
import json
from urllib.error import URLError

import pytest

from action_tracker.localization.ai import QwenMTCompatibleProvider
from action_tracker.localization.providers.base import FakeTranslationProvider, ProviderError, TranslationRequest
from action_tracker.operations import provider_attempt_evidence as module
from action_tracker.operations.storage_foundation import StorageError
from action_tracker.operations import registry_approval_batch as tasks
from action_tracker.database.connection import connect
from test_registry_ingest_checkpoint import setup_committed_ingest


class CountingProvider(FakeTranslationProvider):
    def __init__(self):
        super().__init__(mapping={'name':'商品'})
        self.calls = 0

    def translate(self, request):
        self.calls += 1
        return super().translate(request)


def request():
    return TranslationRequest(sku='1001', fields={'name_es':'Producto'}, requested_fields=('name',),
                              source_hash='source-hash', request_id='fixture')


def test_saved_response_reused_without_second_call_and_scope_is_bound(tmp_path):
    provider = CountingProvider()
    attempt = module.DurableProviderAttempt(tmp_path, provider, attempt_id='task:queue:1')
    first = attempt.translate(request())
    second = attempt.translate(request())
    assert first == second and provider.calls == 1
    with pytest.raises(StorageError, match='SCOPE_CHANGED'):
        attempt.translate(replace(request(), source_hash='changed'))
    result = attempt.directory / 'result.json'
    data = json.loads(result.read_text(encoding='utf8'))
    data['result']['fields']['name'] = '篡改'
    result.write_text(json.dumps(data, ensure_ascii=False), encoding='utf8')
    with pytest.raises(StorageError, match='RESULT_DAMAGED'):
        attempt.translate(request())
    assert provider.calls == 1


def test_interrupted_response_persistence_never_repeats_uncertain_attempt(tmp_path, monkeypatch):
    provider = CountingProvider()
    attempt = module.DurableProviderAttempt(tmp_path, provider, attempt_id='interrupted')
    publish = module._publish_json
    def interrupted(path, value):
        if path.name == 'result.json':
            raise OSError('injected')
        return publish(path, value)
    monkeypatch.setattr(module, '_publish_json', interrupted)
    with pytest.raises(StorageError, match='EVIDENCE_WRITE_FAILED'):
        attempt.translate(request())
    monkeypatch.setattr(module, '_publish_json', publish)
    with pytest.raises(StorageError, match='OUTCOME_UNKNOWN'):
        attempt.translate(request())
    assert provider.calls == 1


def test_retryable_provider_error_is_left_indeterminate(tmp_path):
    class FailedProvider(CountingProvider):
        def translate(self, request):
            self.calls += 1
            raise ProviderError('TIMEOUT', retryable=True)
    provider = FailedProvider()
    attempt = module.DurableProviderAttempt(tmp_path, provider, attempt_id='timeout')
    with pytest.raises(StorageError, match='OUTCOME_UNKNOWN'):
        attempt.translate(request())
    with pytest.raises(StorageError, match='OUTCOME_UNKNOWN'):
        attempt.translate(request())
    assert provider.calls == 1


def test_terminal_provider_error_is_replayed_without_second_call(tmp_path):
    class FailedProvider(CountingProvider):
        def translate(self, request):
            self.calls += 1
            raise ProviderError('BAD_REQUEST', 'invalid', retryable=False, request_hash='req')
    provider = FailedProvider()
    attempt = module.DurableProviderAttempt(tmp_path, provider, attempt_id='terminal')
    for _ in range(2):
        with pytest.raises(ProviderError, match='invalid') as exc:
            attempt.translate(request())
        assert exc.value.code == 'BAD_REQUEST'
        assert exc.value.request_hash == 'req'
    assert provider.calls == 1


def test_attempt_binds_exact_claim_and_rejects_changed_lease(tmp_path):
    path, manager, cfg, source = setup_committed_ingest(tmp_path)
    tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
    claim = {'source_run_id':source['source_run_id'], 'source_commit_id':source['source_commit_id'],
             'ingest_task_id':'ingest', 'worker_id':'workflow-v2:fixture', 'limit':1}
    item = tasks.run_configured_claim_task(cfg, path, 'claim', claim)['claimed'][0]
    provider = CountingProvider()
    attempt = module.provider_attempt_for_claim(cfg, path, provider, claim_task_id='claim',
        queue_id=item['queue_id'], phase='initial', attempt_number=1)
    field = item['requested_fields']
    source_key = {'name':'name_es', 'cat1':'cat1_es', 'cat2':'cat2_es', 'spec':'spec_es',
                  'description':'desc_es', 'details':'details_es'}[field]
    translation = TranslationRequest(sku=item['official_sku'], fields={field:source['records'][0][source_key]},
                                     requested_fields=(field,), source_hash=item['source_hash'])
    with pytest.raises(StorageError, match='CLAIM_SCOPE_CHANGED'):
        attempt.translate(replace(translation, sku='wrong'))
    assert attempt.translate(translation) == attempt.translate(translation)
    assert provider.calls == 1
    evidence = attempt.export_evidence()
    assert evidence['status'] == 'SUCCESS' and len(evidence['attachments']) == 2
    from action_tracker.operations.batch_staging import BatchStagingManager
    staging = BatchStagingManager(tmp_path / 'isolated-candidate-stage')
    staged = staging.stage(batch_id='candidate-evidence', source_type='TEST_EVIDENCE',
        base_commit_id=source['source_commit_id'], payload={'attempt_id':evidence['attempt_id']},
        qa_evidence={'state':'TEST_ONLY'}, source_manifest={'scope':'fixture'}, attachments=evidence['attachments'])
    assert staging.read(staged.batch_id).evidence_hash == staged.evidence_hash
    repair = module.provider_attempt_for_claim(cfg, path, provider, claim_task_id='claim',
        queue_id=item['queue_id'], phase='repair', attempt_number=1)
    assert repair.translate(translation).source_hash == translation.source_hash
    assert provider.calls == 2
    with connect(path) as db:
        db.execute("UPDATE translation_queue SET status='COMPLETED' WHERE queue_id=?", (item['queue_id'],))
    with pytest.raises(StorageError, match='CLAIM_NO_LONGER_CURRENT'):
        attempt.translate(translation)
    assert provider.calls == 2


def test_indeterminate_attempt_remains_blocked_after_queue_reclaim(tmp_path):
    path, manager, cfg, source = setup_committed_ingest(tmp_path)
    tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
    claim = {'source_run_id':source['source_run_id'], 'source_commit_id':source['source_commit_id'],
             'ingest_task_id':'ingest', 'worker_id':'workflow-v2:fixture', 'limit':1}
    item = tasks.run_configured_claim_task(cfg, path, 'claim1', claim)['claimed'][0]
    class TimeoutProvider(CountingProvider):
        def translate(self, request):
            self.calls += 1
            raise ProviderError('TIMEOUT', retryable=True)
    provider = TimeoutProvider()
    field = item['requested_fields']
    source_key = {'name':'name_es', 'cat1':'cat1_es', 'cat2':'cat2_es', 'spec':'spec_es',
                  'description':'desc_es', 'details':'details_es'}[field]
    translation = TranslationRequest(sku=item['official_sku'], fields={field:source['records'][0][source_key]},
                                     requested_fields=(field,), source_hash=item['source_hash'])
    attempt = module.provider_attempt_for_claim(cfg, path, provider, claim_task_id='claim1',
        queue_id=item['queue_id'], phase='initial', attempt_number=1)
    with pytest.raises(StorageError, match='OUTCOME_UNKNOWN'):
        attempt.translate(translation)
    with connect(path) as db:
        db.execute("UPDATE translation_queue SET status='RETRY' WHERE queue_id=?", (item['queue_id'],))
    next_item = tasks.run_configured_claim_task(cfg, path, 'claim2', claim)['claimed'][0]
    assert next_item['queue_id'] == item['queue_id']
    next_attempt = module.provider_attempt_for_claim(cfg, path, provider, claim_task_id='claim2',
        queue_id=item['queue_id'], phase='initial', attempt_number=1)
    with pytest.raises(StorageError, match='OUTCOME_UNKNOWN'):
        next_attempt.translate(translation)
    with pytest.raises(StorageError, match='OUTCOME_UNKNOWN'):
        module.provider_attempt_for_claim(cfg, path, provider, claim_task_id='claim2',
            queue_id=item['queue_id'], phase='repair', attempt_number=1)
    with pytest.raises(StorageError, match='CONTEXT_INVALID'):
        module.provider_attempt_for_claim(cfg, path, provider, claim_task_id='claim2',
            queue_id=item['queue_id'], phase='initial', attempt_number=2)
    assert provider.calls == 1


def test_response_is_preserved_but_not_returned_if_claim_changes_during_call(tmp_path):
    path, manager, cfg, source = setup_committed_ingest(tmp_path)
    tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
    claim = {'source_run_id':source['source_run_id'], 'source_commit_id':source['source_commit_id'],
             'ingest_task_id':'ingest', 'worker_id':'workflow-v2:fixture', 'limit':1}
    item = tasks.run_configured_claim_task(cfg, path, 'claim', claim)['claimed'][0]
    class ClaimChangingProvider(CountingProvider):
        def translate(self, request):
            response = super().translate(request)
            with connect(path) as db:
                db.execute("UPDATE translation_queue SET status='RETRY' WHERE queue_id=?", (item['queue_id'],))
            return response
    provider = ClaimChangingProvider()
    field = item['requested_fields']
    source_key = {'name':'name_es', 'cat1':'cat1_es', 'cat2':'cat2_es', 'spec':'spec_es',
                  'description':'desc_es', 'details':'details_es'}[field]
    translation = TranslationRequest(sku=item['official_sku'], fields={field:source['records'][0][source_key]},
                                     requested_fields=(field,), source_hash=item['source_hash'])
    attempt = module.provider_attempt_for_claim(cfg, path, provider, claim_task_id='claim',
        queue_id=item['queue_id'], phase='initial', attempt_number=1)
    with pytest.raises(StorageError, match='CLAIM_NO_LONGER_CURRENT'):
        attempt.translate(translation)
    assert (attempt.directory / 'result.json').is_file()
    assert provider.calls == 1


def test_worker_stops_on_uncertain_provider_outcome_without_marking_queue_failed(tmp_path):
    from action_tracker.localization.registry.repository import LocalizationRegistry
    from action_tracker.localization.resolver import TranslationResolver
    from action_tracker.localization.worker import TranslationQueueWorker
    path, manager, cfg, source = setup_committed_ingest(tmp_path)
    tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
    claim = {'source_run_id':source['source_run_id'], 'source_commit_id':source['source_commit_id'],
             'ingest_task_id':'ingest', 'worker_id':'workflow-v2:fixture', 'limit':1}
    claimed = tasks.run_configured_claim_task(cfg, path, 'claim', claim)['claimed']
    class TimeoutProvider(CountingProvider):
        def translate(self, request):
            self.calls += 1
            raise ProviderError('TIMEOUT', retryable=True)
    provider = TimeoutProvider()
    registry = LocalizationRegistry(path, role='PRIMARY')
    resolver = TranslationResolver(db_path=path, registry=registry, provider=provider)
    worker = TranslationQueueWorker(registry, resolver)
    def factory(item, phase):
        return module.provider_attempt_for_claim(cfg, path, provider, claim_task_id='claim',
            queue_id=item['queue_id'], phase=phase, attempt_number=1)
    def no_candidate(**kwargs):
        pytest.fail('uncertain provider must never create a candidate')
    def not_found(item):
        return {'status':'NOT_FOUND'}
    with pytest.raises(StorageError, match='OUTCOME_UNKNOWN'):
        worker.process_once(limit=1, worker_id=claim['worker_id'], run_id=claim['source_run_id'],
                            preclaimed=claimed, attempt_factory=factory, candidate_sink=no_candidate, candidate_reconcile=not_found)
    with connect(path) as db:
        assert db.execute('SELECT status FROM translation_queue WHERE queue_id=?', (claimed[0]['queue_id'],)).fetchone()[0] == 'CLAIMED'
    assert provider.calls == 1
    with pytest.raises(StorageError, match='OUTCOME_UNKNOWN'):
        worker.process_once(limit=1, worker_id=claim['worker_id'], run_id=claim['source_run_id'],
                            preclaimed=claimed, attempt_factory=factory, candidate_sink=no_candidate, candidate_reconcile=not_found)
    assert provider.calls == 1
    attempt = factory(claimed[0], 'initial')
    (attempt.directory / 'result.json').write_text('{invalid', encoding='utf8')
    with pytest.raises(StorageError, match='EVIDENCE_ERROR'):
        worker.process_once(limit=1, worker_id=claim['worker_id'], run_id=claim['source_run_id'],
                            preclaimed=claimed, attempt_factory=factory, candidate_sink=no_candidate, candidate_reconcile=not_found)
    with connect(path) as db:
        assert db.execute('SELECT status FROM translation_queue WHERE queue_id=?', (claimed[0]['queue_id'],)).fetchone()[0] == 'CLAIMED'
    resolver.close()


def test_worker_does_not_write_unstaged_terminal_failure(tmp_path):
    from action_tracker.localization.registry.repository import LocalizationRegistry
    from action_tracker.localization.resolver import TranslationResolver
    from action_tracker.localization.worker import TranslationQueueWorker
    path, manager, cfg, source = setup_committed_ingest(tmp_path)
    tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
    claim = {'source_run_id':source['source_run_id'], 'source_commit_id':source['source_commit_id'],
             'ingest_task_id':'ingest', 'worker_id':'workflow-v2:fixture', 'limit':1}
    claimed = tasks.run_configured_claim_task(cfg, path, 'claim', claim)['claimed']
    class FailedProvider(CountingProvider):
        def translate(self, request):
            self.calls += 1
            raise ProviderError('BAD_REQUEST', 'invalid', retryable=False, request_hash='req')
    provider = FailedProvider()
    registry = LocalizationRegistry(path, role='PRIMARY')
    resolver = TranslationResolver(db_path=path, registry=registry, provider=provider)
    worker = TranslationQueueWorker(registry, resolver)
    def factory(item, phase):
        return module.provider_attempt_for_claim(cfg, path, provider, claim_task_id='claim',
            queue_id=item['queue_id'], phase=phase, attempt_number=1)
    for _ in range(2):
        with pytest.raises(StorageError, match='QUEUE_OUTCOME_STAGING_REQUIRED:PROVIDER_ERROR'):
            worker.process_once(limit=1, worker_id=claim['worker_id'], run_id=claim['source_run_id'],
                preclaimed=claimed, attempt_factory=factory, candidate_sink=lambda **kw:None,
                candidate_reconcile=lambda item:{'status':'NOT_FOUND'})
    with connect(path) as db:
        assert db.execute('SELECT status FROM translation_queue WHERE queue_id=?', (claimed[0]['queue_id'],)).fetchone()[0] == 'CLAIMED'
    assert provider.calls == 1
    resolver.close()



def test_qwen_wire_error_is_not_retried_under_durable_intent(tmp_path, monkeypatch):
    monkeypatch.setenv("ACTION_TEST_QWEN_KEY", "fixture")
    requests = []

    def offline(request, timeout):
        requests.append(request.full_url)
        raise URLError("connection interrupted")

    monkeypatch.setattr("action_tracker.localization.providers.qwen_mt.urllib.request.urlopen", offline)
    provider = QwenMTCompatibleProvider("https://example.invalid/compatible-mode/v1",
        api_key_env="ACTION_TEST_QWEN_KEY", max_retries=2, backoff_seconds=0, rate_limit_per_second=0)
    attempt = module.DurableProviderAttempt(tmp_path, provider, attempt_id="qwen-wire-interrupted")
    for _ in range(2):
        with pytest.raises(StorageError, match="OUTCOME_UNKNOWN"):
            attempt.translate(request())
    assert len(requests) == 1
    assert (attempt.directory / "intent.json").is_file()
    assert not (attempt.directory / "result.json").exists()
