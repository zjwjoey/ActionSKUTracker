"""Experimental atomic candidate mutation; caller must stage recovery evidence.

This helper deliberately cannot open or commit a transaction and does not
alter the applied Chinese projection or approve a revision.
"""
from __future__ import annotations

import json

from ..database.repository import _localization_source_values
from ..localization.contracts import source_hash
from ..services.hashing import localization_source_hash
from .candidate_qa_evidence import evaluate_candidate, require_candidate_ready
from .storage_foundation import StorageError


def commit_candidate_in_transaction(db, registry, engine, *, item: dict, worker_id: str,
                                    target: str, provider: dict, terminology=()) -> dict:
    registry._validate_transaction(db)
    if (not isinstance(item, dict) or not isinstance(provider, dict) or not worker_id or
        not item.get('queue_id') or not item.get('official_sku') or not item.get('source_hash') or
        not item.get('requested_fields') or not item.get('run_id')):
        raise StorageError('CANDIDATE_REQUEST_INVALID')
    queue = db.execute('''SELECT official_sku,source_hash,requested_fields,run_id,status,last_error
        FROM translation_queue WHERE queue_id=?''', (item['queue_id'],)).fetchone()
    if (queue is None or tuple(queue[:4]) != (item['official_sku'], item['source_hash'],
        item['requested_fields'], item['run_id']) or queue[4] != 'CLAIMED' or queue[5] != worker_id):
        raise StorageError('CANDIDATE_QUEUE_CHANGED')
    raw = db.execute('''SELECT source_fields_json FROM translation_source_versions
        WHERE official_sku=? AND source_hash=? ORDER BY created_at DESC LIMIT 1''',
        (item['official_sku'], item['source_hash'])).fetchone()
    if raw is None:
        raise StorageError('CANDIDATE_SOURCE_MISSING')
    try:
        facts = json.loads(raw[0])
    except (ValueError, TypeError) as exc:
        raise StorageError('CANDIDATE_SOURCE_INVALID') from exc
    if not isinstance(facts, dict) or source_hash(facts) != item['source_hash']:
        raise StorageError('CANDIDATE_SOURCE_CHANGED')
    official = db.execute('''SELECT p.name_es,es.name,es.cat1,es.cat2,es.spec,es.description,es.details
        FROM products p LEFT JOIN product_localizations es ON es.official_sku=p.official_sku AND es.language='es'
        WHERE p.official_sku=?''', (item['official_sku'],)).fetchone()
    if official is None or localization_source_hash(_localization_source_values(official[0], official[1:])) != item['source_hash']:
        raise StorageError('CANDIDATE_OFFICIAL_SOURCE_CHANGED')
    record = {'sku':item['official_sku'], **facts}
    evidence = evaluate_candidate(engine, record, item['requested_fields'], target, terminology=terminology)
    require_candidate_ready(evidence)
    qa, canonical = evidence['qa'], evidence['canonical']
    if not provider.get('provider') or not provider.get('model'):
        raise StorageError('CANDIDATE_PROVIDER_INVALID')
    call_id = None
    if provider.get('is_external') is True:
        if not provider.get('request_hash') or not provider.get('response_hash'):
            raise StorageError('CANDIDATE_PROVIDER_HASH_MISSING')
        call_id = registry.record_provider_call(provider=provider['provider'], model=provider['model'],
            request_hash=provider['request_hash'], response_hash=provider['response_hash'],
            source_hash=item['source_hash'], status='COMPLETED', usage=provider.get('usage') or {},
            request_id=provider.get('request_id'), retry_count=int(provider.get('retry_count') or 0), transaction=db)
    revision = registry.record_revision_for_sku(item['official_sku'], item['requested_fields'], target,
        source_hash=item['source_hash'], provider=provider['provider'], model=provider['model'],
        repair_reason='TRANSLATION_QUEUE_WORKER', qa_status='PASS',
        canonical_qa_status=str(canonical.get('status') or 'NOT_REQUIRED'),
        request_hash=provider.get('request_hash'), response_hash=provider.get('response_hash'),
        request_id=provider.get('request_id'), provider_call_id=call_id,
        provenance=provider.get('provenance') or {}, terminology_version=provider.get('terminology_version'),
        canonical_findings=tuple(canonical.get('findings') or ()), transaction=db)
    for layer, findings in (('FACT', qa.get('findings') or ()), ('CANONICAL', canonical.get('findings') or ())):
        for finding in findings:
            registry.record_finding(revision, rule_id=str(finding.get('rule_id') or 'QA_FAILURE'),
                severity=str(finding.get('severity') or 'HIGH'), field_name=item['requested_fields'],
                qa_layer=layer, blocking=bool(finding.get('blocking', True)),
                evidence=dict(finding.get('evidence') or {}), transaction=db)
    if not registry.complete_queue(item['queue_id'], transaction=db):
        raise StorageError('CANDIDATE_QUEUE_CHANGED')
    return {'revision_id':revision, 'provider_call_id':call_id, 'qa_evidence':evidence}
