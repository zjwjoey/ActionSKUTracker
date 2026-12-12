"""CI_SAFE: staged candidates retain the worker's two QA layers."""
import json
from dataclasses import asdict
import pytest

from action_tracker.localization.engine import LocalizationEngine
from action_tracker.operations.candidate_qa_evidence import evaluate_candidate, require_candidate_ready, replay_provider_repair
from action_tracker.operations.storage_foundation import StorageError


def test_recheck_is_deterministic_and_rejects_changed_source_numbers():
    engine = LocalizationEngine()
    source = {'sku':'1001', 'name_es':'Producto', 'spec_es':'2 unidades'}
    good = evaluate_candidate(engine, source, 'spec', '2件')
    assert good == evaluate_candidate(engine, source, 'spec', '2件')
    require_candidate_ready(good)
    bad = evaluate_candidate(engine, source, 'spec', '5件')
    assert bad['qa']['status'] != 'PASS'
    with pytest.raises(StorageError, match='CANDIDATE_QA_BLOCKED'):
        require_candidate_ready(bad)


def test_missing_and_empty_candidates_fail_without_guessing():
    engine = LocalizationEngine()
    with pytest.raises(StorageError, match='INPUT_INVALID'):
        evaluate_candidate(engine, {'sku':'1001', 'name_es':'Producto'}, 'name', '')
    with pytest.raises(StorageError, match='SOURCE_INVALID'):
        evaluate_candidate(engine, {'name_es':'Producto'}, 'name', '商品')


def test_repair_replays_the_exact_request_without_provider_io():
    from action_tracker.localization.contracts import SourceFacts
    from action_tracker.localization.providers.base import FakeTranslationProvider
    from action_tracker.localization.repair import repair_field
    engine = LocalizationEngine()
    source = {'sku':'1001', 'name_es':'Producto', 'spec_es':'2 unidades'}
    plan = engine.resolve(source)
    class CapturingProvider(FakeTranslationProvider):
        captured = None
        response = None
        def translate(self, request):
            self.captured = json.loads(json.dumps(asdict(request), ensure_ascii=False))
            self.response = super().translate(request)
            return self.response
    fake = CapturingProvider(mapping={'spec':'2件'})
    actual = repair_field(source, 'spec', '5件', repair_reason='TRANSLATION_QUEUE_QA_REPAIR', provider=fake,
        terminology=(), semantic_facts=tuple(plan.semantic_facts or ()),
        generation_semantic_facts=engine.generation_semantic_facts(SourceFacts.from_record(source)), context=plan.context)
    assert actual.value == '2件'
    frozen_response = json.loads(json.dumps(asdict(fake.response), ensure_ascii=False))
    replay = replay_provider_repair(LocalizationEngine(), source, 'spec', initial_response={'fields':{'spec':'5件'}},
                                    initial_terms=[], repair_request=fake.captured, repair_response=frozen_response)
    assert replay['value'] == actual.value and replay['qa'] == actual.qa
    with pytest.raises(StorageError, match='REPAIR_REQUEST_MISMATCH'):
        replay_provider_repair(LocalizationEngine(), source, 'spec', initial_response={'fields':{'spec':'5件'}},
            initial_terms=[], repair_request={**fake.captured,'sku':'other'}, repair_response=frozen_response)
