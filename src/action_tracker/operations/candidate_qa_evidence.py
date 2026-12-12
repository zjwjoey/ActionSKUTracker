"""Re-evaluate the existing worker QA layers for a staged candidate.

This isolated helper does not approve or persist a translation. Its caller
must bind the source, terminology and knowledge snapshot before use.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict

from ..localization.canonical_qa import canonical_guard
from ..localization.contracts import CANONICAL_AI_FIELDS, SourceFacts
from ..localization.product_family import context_for_field
from ..localization.qa import guard_translation
from .storage_foundation import StorageError


def evaluate_candidate(engine, record: Mapping, field_name: str, value: str, *, terminology=()) -> dict:
    if (not isinstance(record, Mapping) or field_name not in CANONICAL_AI_FIELDS or
        not isinstance(value, str) or not value.strip() or not isinstance(terminology, (list, tuple)) or
        any(not isinstance(item, Mapping) for item in terminology)):
        raise StorageError('CANDIDATE_QA_INPUT_INVALID')
    source = SourceFacts.from_record(record)
    if not source.sku:
        raise StorageError('CANDIDATE_QA_SOURCE_INVALID')
    plan = engine.resolve(record)
    context = getattr(plan, 'context', None)
    facts = tuple(getattr(plan, 'semantic_facts', ()) or ())
    qa = guard_translation(source, {field_name:value}, (field_name,), terminology=tuple(terminology),
                           semantic_facts=facts, context=context)
    canonical = (canonical_guard(context_for_field(context, field_name), {field_name:value}, production=False)
                 if context is not None else {'status':'NOT_REQUIRED', 'findings':[], 'runtime_blocking':False})
    result = {'format':'ACTION_CANDIDATE_QA_V1', 'sku':source.sku, 'source_hash':source.source_hash,
              'field':field_name, 'target':value, 'qa':qa, 'canonical':canonical,
              'policy_version':str(getattr(engine, 'policy_version', '') or '')}
    try:
        raw = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf8')
    except (TypeError, ValueError) as exc:
        raise StorageError('CANDIDATE_QA_EVIDENCE_INVALID') from exc
    result['evidence_sha256'] = hashlib.sha256(raw).hexdigest()
    return result


def require_candidate_ready(evidence: dict) -> None:
    """Apply the worker's existing factual and canonical runtime blockers."""
    if (not isinstance(evidence, dict) or evidence.get('format') != 'ACTION_CANDIDATE_QA_V1' or
        (evidence.get('qa') or {}).get('status') != 'PASS' or
        ((evidence.get('canonical') or {}).get('status') == 'FAIL' and
         bool((evidence.get('canonical') or {}).get('runtime_blocking')))):
        raise StorageError('CANDIDATE_QA_BLOCKED')


def replay_provider_repair(engine, record: Mapping, field_name: str, *, initial_response: dict,
                           initial_terms: list, repair_request: dict, repair_response: dict) -> dict:
    """Replay the existing deterministic repair path without contacting a provider."""
    from ..localization.policy import strip_forbidden_display_tokens
    from ..localization.providers.base import TranslationResponse
    from ..localization.repair import repair_field
    from ..localization.resolver import _repair_common_english_residuals
    if (field_name not in CANONICAL_AI_FIELDS or not isinstance(initial_response, dict) or
        not isinstance(repair_request, dict) or not isinstance(repair_response, dict) or
        not isinstance(initial_terms, list)):
        raise StorageError('CANDIDATE_REPAIR_EVIDENCE_INVALID')
    source = SourceFacts.from_record(record)
    names = {'name':'name_es', 'cat1':'cat1_es', 'cat2':'cat2_es', 'spec':'spec_es',
             'description':'desc_es', 'details':'details_es'}
    text = str(getattr(source, names[field_name]) or '')
    tokens = [str(f.source_text or '').strip() for f in engine.generation_semantic_facts(source)
              if field_name == 'name' and f.semantic_type in {'BRAND','IP_CHARACTER'} and
              (not f.source_field or f.source_field == names[field_name]) and str(f.source_text or '').strip()]
    initial = _repair_common_english_residuals(str((initial_response.get('fields') or {}).get(field_name) or ''), text, field_name)
    if tokens:
        initial = strip_forbidden_display_tokens(initial, tokens)
    if not initial:
        raise StorageError('CANDIDATE_REPAIR_EVIDENCE_INVALID')
    plan = engine.resolve(record)
    class FrozenProvider:
        calls = 0
        def translate(self, actual):
            self.calls += 1
            canonical = json.loads(json.dumps(asdict(actual), ensure_ascii=False, sort_keys=True))
            if canonical != repair_request:
                raise StorageError('CANDIDATE_REPAIR_REQUEST_MISMATCH')
            try:
                return TranslationResponse(**repair_response)
            except TypeError as exc:
                raise StorageError('CANDIDATE_REPAIR_EVIDENCE_INVALID') from exc
    provider = FrozenProvider()
    result = repair_field(record, field_name, initial, repair_reason='TRANSLATION_QUEUE_QA_REPAIR',
        provider=provider, terminology=tuple(initial_terms), semantic_facts=tuple(plan.semantic_facts or ()),
        generation_semantic_facts=engine.generation_semantic_facts(source), context=plan.context)
    if provider.calls != 1:
        raise StorageError('CANDIDATE_REPAIR_NOT_REQUIRED')
    return {'value':result.value, 'qa':result.qa, 'repair_source':result.repair_source}
