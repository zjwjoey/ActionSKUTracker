"""Experimental task-level approval staging; not wired into production."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import copy
from pathlib import Path

from ..database.connection import connect
from ..localization.registry.repository import LocalizationRegistry
from .backup_manager import BackupManager, _exclusive_lock, _json, _publish_json
from .batch_staging import BatchStagingManager, attachment_filename
from .registry_delta import apply_registry_delta, write_registry_delta
from .storage_foundation import StorageError, database_identity, read_database, sha256_file


def _marker_key(task_id: str) -> str:
    if not isinstance(task_id, str) or not task_id or len(task_id) > 500:
        raise StorageError('REGISTRY_APPROVAL_TASK_ID_INVALID')
    return 'registry_approval_task:' + hashlib.sha256(task_id.encode()).hexdigest()


def _validate_ingest_source(db, request: dict, *, restored: bool = False) -> None:
    """Bind a registry-ingest task to the committed source without filling gaps."""
    from ..database.repository import _localization_source_values
    from ..localization.contracts import source_hash
    if (not isinstance(request, dict) or request.get('source_ready') is not True or
        not isinstance(request.get('records'), list) or not request['records'] or
        not request.get('source_commit_id') or not request.get('source_run_id') or not request.get('observed_at') or
        database_identity(db)['commit_id'] != request['source_commit_id']):
        raise StorageError('REGISTRY_INGEST_CONTEXT_INVALID')
    if request.get('fact_commit_id') is not None:
        _validate_committed_ingest_scope(db, request)
    seen = set()
    fields = ('name_es', 'cat1_es', 'cat2_es', 'spec_es', 'desc_es', 'details_es')
    aliases = {'desc_es':'description_es', 'details_es':'product_details_es'}
    for record in request['records']:
        if not isinstance(record, dict):
            raise StorageError('REGISTRY_INGEST_RECORD_INVALID')
        sku = str(record.get('sku') or record.get('official_sku') or '').strip()
        if not sku or sku in seen:
            raise StorageError('REGISTRY_INGEST_SKU_INVALID')
        seen.add(sku)
        official = db.execute('''SELECT p.name_es,es.name,es.cat1,es.cat2,es.spec,es.description,es.details
            FROM products p LEFT JOIN product_localizations es ON es.official_sku=p.official_sku AND es.language='es'
            WHERE p.official_sku=?''', (sku,)).fetchone()
        if official is None:
            raise StorageError('REGISTRY_INGEST_PRODUCT_MISSING')
        source = _localization_source_values(official[0], official[1:])
        values = {}
        for key in fields:
            present = next((k for k in (key, aliases.get(key)) if k is not None and k in record), None)
            value = record.get(present) if present else None
            values[key] = None if value is None else str(value).strip()
            # A missing observation is not filled from an earlier stored value.
            # A supplied empty value is still a claim and must match the source.
            if values[key] is not None and values[key] != str(source[key] or '').strip():
                raise StorageError('REGISTRY_INGEST_SOURCE_CHANGED:' + sku + ':' + key)
        if restored and db.execute('''SELECT 1 FROM translation_source_versions
                WHERE official_sku=? AND source_hash=?''', (sku, source_hash(values))).fetchone() is None:
            raise StorageError('REGISTRY_INGEST_RESTORED_SOURCE_MISSING:' + sku)


def _validate_committed_ingest_scope(db, request: dict) -> None:
    """Recheck the exact committed observation and its collection QA in this transaction."""
    from ..data_quality.collection.gates import collection_commit_allowed
    from ..database.production import CommitBundle, ProductionWriter
    from .registry import committed_registry_records
    run_id, fact_id, day = request['source_run_id'], request['fact_commit_id'], request['observed_at']
    row = db.execute('''SELECT e.evidence_json FROM commit_batches b JOIN runs r ON r.run_id=b.run_id
        JOIN run_evidence e ON e.run_id=r.run_id WHERE b.commit_id=? AND b.run_id=? AND b.status='COMMITTED'
        AND r.run_date=? AND r.dry_run=0 AND r.qa_state IN ('PASS','PASS_PRESENCE_ONLY')''',
        (fact_id, run_id, day)).fetchone()
    if row is None:
        raise StorageError('REGISTRY_INGEST_COMMITTED_SOURCE_MISSING')
    try:
        evidence = json.loads(row[0] or '{}')
        state = str(evidence.get('collection_quality_state') or '')
        metrics = evidence.get('collection_metrics_hash')
        if (evidence.get('commit_scope') in {'POSITIVE_FACTS_ONLY', 'HISTORICAL_FACTS_ONLY'} or not metrics or
            not collection_commit_allowed(state, override=bool(evidence.get('collection_quality_override')),
                override_evidence=evidence.get('collection_quality_override_evidence') or {},
                run_id=run_id, metrics_hash=metrics, requires_collection_integrity=True)):
            raise StorageError('REGISTRY_INGEST_COLLECTION_NOT_READY')
        bundle = CommitBundle(run_id=run_id, observation_date=day, qa_state='PASS', run_record=evidence,
                              collection_quality_state=state, requires_collection_integrity=True)
        ProductionWriter._validate_collection_quality_evidence(db, bundle)
        source_path = next(row[2] for row in db.execute('PRAGMA database_list') if row[1] == 'main')
        official = committed_registry_records({'storage':{'db_path':source_path}}, source_run_id=run_id,
                                               fact_commit_id=fact_id, business_date=day, transaction=db)
    except (ValueError, TypeError, KeyError, StopIteration) as exc:
        raise StorageError('REGISTRY_INGEST_COMMITTED_SOURCE_INVALID') from exc
    keys = ('name_es', 'cat1_es', 'cat2_es', 'spec_es', 'desc_es', 'details_es')
    def canonical(records):
        result = {}
        for item in records:
            if not isinstance(item, dict):
                raise StorageError('REGISTRY_INGEST_RECORD_INVALID')
            sku = str(item.get('sku') or item.get('official_sku') or '').strip()
            if not sku or sku in result or any(key not in item for key in keys):
                raise StorageError('REGISTRY_INGEST_COMMITTED_SCOPE_MISMATCH')
            result[sku] = (tuple(None if item[key] is None else str(item[key]).strip() for key in keys),
                           item.get('_registry_allowed_fields'), item.get('_registry_observed_at'))
        return result
    if canonical(request['records']) != canonical(official):
        raise StorageError('REGISTRY_INGEST_COMMITTED_SCOPE_MISMATCH')


def _validate_claim_request(db, staging: BatchStagingManager, request: dict) -> None:
    if (not isinstance(request, dict) or not request.get('source_run_id') or not request.get('source_commit_id') or
        not request.get('worker_id') or not request.get('ingest_task_id') or type(request.get('limit')) is not int or
        request['limit'] < 1 or database_identity(db)['commit_id'] != request['source_commit_id']):
        raise StorageError('REGISTRY_CLAIM_CONTEXT_INVALID')
    prior = staging.read(request['ingest_task_id'])
    payload = _json(prior.directory / 'payload.json')
    receipt_path = prior.directory / 'registry_committed.json'
    if not receipt_path.is_file() or receipt_path.is_symlink():
        raise StorageError('REGISTRY_CLAIM_INGEST_EVIDENCE_MISSING')
    receipt = _json(receipt_path)
    marker = db.execute('SELECT value FROM schema_metadata WHERE key=?', (_marker_key(request['ingest_task_id']),)).fetchone()
    ingest = payload.get('ingest_request') or {}
    if (prior.source_type != 'REGISTRY_APPROVAL_TASK' or marker is None or json.loads(marker[0]) != receipt or
        receipt.get('format') != 'ACTION_REGISTRY_APPROVAL_COMMIT_V1' or
        receipt.get('task_id') != request['ingest_task_id'] or
        receipt.get('base_commit_id') != request['source_commit_id'] or
        receipt.get('database_id') != database_identity(db)['metadata'].get('database_id') or
        prior.payload_hash != receipt.get('payload_hash') or
        prior.evidence_hash != receipt.get('evidence_hash') or payload.get('actor') != 'service:workflow-v2-source-ingest' or
        not ingest.get('fact_commit_id') or ingest.get('source_run_id') != request['source_run_id'] or
        ingest.get('source_commit_id') != request['source_commit_id']):
        raise StorageError('REGISTRY_CLAIM_INGEST_NOT_PROVEN')


def _validate_restored_claim(db, request: dict, claimed) -> None:
    if not isinstance(claimed, list) or len(claimed) > request['limit']:
        raise StorageError('REGISTRY_CLAIM_RESULT_INVALID')
    seen = set()
    keys = ('queue_id', 'official_sku', 'language', 'source_hash', 'requested_fields', 'retry_count', 'run_id')
    for item in claimed:
        if not isinstance(item, dict) or not item.get('queue_id') or item['queue_id'] in seen:
            raise StorageError('REGISTRY_CLAIM_RESULT_INVALID')
        seen.add(item['queue_id'])
        row = db.execute('''SELECT queue_id,official_sku,language,source_hash,requested_fields,retry_count,run_id,
            status,last_error,claimed_at FROM translation_queue WHERE queue_id=?''', (item['queue_id'],)).fetchone()
        if (row is None or any(row[i] != item.get(key) for i, key in enumerate(keys)) or
            row[6] != request['source_run_id'] or row[7] != 'CLAIMED' or
            row[8] != request['worker_id'] or not row[9]):
            raise StorageError('REGISTRY_CLAIM_RESTORED_RESULT_MISMATCH')


def _validate_outcome_claim(db, staging: BatchStagingManager, request: dict, *, restored=False) -> dict:
    if (not isinstance(request, dict) or not isinstance(request.get('item'), dict) or
        not request.get('claim_task_id') or not request.get('worker_id') or
        request.get('action') not in {'BLOCK', 'FAIL'} or not isinstance(request.get('error'), str) or
        not request['error'] or len(request['error']) > 1000 or type(request.get('retry')) is not bool or
        (request['action'] == 'BLOCK' and request['retry'])):
        raise StorageError('QUEUE_OUTCOME_CONTEXT_INVALID')
    batch = staging.read(request['claim_task_id'])
    payload = _json(batch.directory / 'payload.json')
    receipt_path = batch.directory / 'registry_committed.json'
    if not receipt_path.is_file() or receipt_path.is_symlink():
        raise StorageError('QUEUE_OUTCOME_CLAIM_EVIDENCE_MISSING')
    receipt = _json(receipt_path)
    marker = db.execute('SELECT value FROM schema_metadata WHERE key=?', (_marker_key(request['claim_task_id']),)).fetchone()
    claim, claimed = payload.get('claim_request') or {}, payload.get('claimed')
    if (batch.source_type != 'REGISTRY_APPROVAL_TASK' or payload.get('actor') != 'service:workflow-v2-queue-claim' or
        marker is None or json.loads(marker[0]) != receipt or receipt.get('task_id') != request['claim_task_id'] or
        receipt.get('database_id') != database_identity(db)['metadata'].get('database_id') or
        receipt.get('payload_hash') != batch.payload_hash or receipt.get('evidence_hash') != batch.evidence_hash or
        not isinstance(claimed, list) or claimed.count(request['item']) != 1 or claim.get('worker_id') != request['worker_id']):
        raise StorageError('QUEUE_OUTCOME_CLAIM_EVIDENCE_INVALID')
    _validate_claim_request(db, staging, claim)
    if not restored:
        _validate_restored_claim(db, claim, [request['item']])
    return claim


def _validate_restored_outcome(db, request: dict, result: dict) -> None:
    if not isinstance(result, dict) or result.get('status') not in {'BLOCKED','RETRY','FAILED'} or type(result.get('retry_count')) is not int:
        raise StorageError('QUEUE_OUTCOME_RESULT_INVALID')
    item = request['item']
    row = db.execute('''SELECT official_sku,source_hash,requested_fields,run_id,status,last_error,retry_count
        FROM translation_queue WHERE queue_id=?''', (item['queue_id'],)).fetchone()
    expected_status = 'BLOCKED' if request['action'] == 'BLOCK' else ('RETRY' if request['retry'] and result['retry_count'] <= 3 else 'FAILED')
    expected_count = int(item.get('retry_count') or 0) + (1 if request['action'] == 'FAIL' else 0)
    if (row is None or tuple(row[:4]) != (item['official_sku'],item['source_hash'],item['requested_fields'],item['run_id']) or
        row[4] != expected_status or row[4] != result['status'] or row[5] != request['error'] or
        int(row[6] or 0) != expected_count or expected_count != result['retry_count']):
        raise StorageError('QUEUE_OUTCOME_RESTORED_MISMATCH')


def _validate_outcome_provider(db, staging: BatchStagingManager, request: dict, artifacts: dict) -> dict | None:
    """Verify an explicitly terminal provider error against its staged attempt."""
    if request.get('cause') not in {'PROVIDER_TERMINAL', 'QA_REJECTION', 'NO_RESOLUTION'}:
        raise StorageError('QUEUE_OUTCOME_CAUSE_UNPROVEN')
    if request.get('cause') != 'PROVIDER_TERMINAL':
        return None
    from .provider_attempt_evidence import _digest
    from ..localization.providers.base import TranslationRequest
    _validate_outcome_current_source(db, request['item'])
    intent_id, result_id = request.get('provider_intent_sha256'), request.get('provider_result_sha256')
    if not intent_id or not result_id or intent_id == result_id or intent_id not in artifacts or result_id not in artifacts:
        raise StorageError('QUEUE_OUTCOME_PROVIDER_EVIDENCE_MISSING')
    paths = [Path(artifacts[intent_id]), Path(artifacts[result_id])]
    if any(not path.is_file() or path.is_symlink() or sha256_file(path) != digest
           for path, digest in zip(paths, (intent_id, result_id))):
        raise StorageError('QUEUE_OUTCOME_PROVIDER_EVIDENCE_CHANGED')
    intent, result = (_json(path) for path in paths)
    binding, data, error = intent.get('binding') or {}, intent.get('request') or {}, result.get('result') or {}
    item = request['item']
    claim_batch = staging.read(request['claim_task_id'])
    if (intent.get('format') != 'ACTION_PROVIDER_ATTEMPT_V1' or result.get('format') != 'ACTION_PROVIDER_ATTEMPT_RESULT_V1' or
        result.get('status') != 'TERMINAL_ERROR' or intent.get('attempt_id') != result.get('attempt_id') or
        binding.get('queue_id') != item.get('queue_id') or binding.get('claim_task_id') != request['claim_task_id'] or
        binding.get('claim_payload_hash') != claim_batch.payload_hash or binding.get('database_id') != database_identity(db)['metadata'].get('database_id') or
        binding.get('phase') not in {'initial','repair'} or binding.get('attempt_number') != 1 or
        intent.get('request_sha256') != _digest(data) or result.get('request_sha256') != intent.get('request_sha256') or
        result.get('result_sha256') != _digest(error) or data.get('sku') != item.get('official_sku') or
        data.get('source_hash') != item.get('source_hash') or data.get('requested_fields') != [item.get('requested_fields')] or
        not error.get('code') or request.get('retry') is not False):
        raise StorageError('QUEUE_OUTCOME_PROVIDER_EVIDENCE_INVALID')
    source = db.execute('''SELECT source_fields_json FROM translation_source_versions
        WHERE official_sku=? AND source_hash=? ORDER BY created_at DESC LIMIT 1''',
        (item['official_sku'], item['source_hash'])).fetchone()
    fields = {'name':'name_es', 'cat1':'cat1_es', 'cat2':'cat2_es', 'spec':'spec_es',
              'description':'desc_es', 'details':'details_es'}
    try:
        frozen = TranslationRequest(**data)
        source_text = str(json.loads(source[0]).get(fields[item['requested_fields']]) or '')
    except (TypeError, ValueError, KeyError, IndexError) as exc:
        raise StorageError('QUEUE_OUTCOME_PROVIDER_EVIDENCE_INVALID') from exc
    expected_action = 'BLOCK' if 'PROTECTED_TOKEN' in str(error['code']).upper() else 'FAIL'
    expected_error = f"{error['code']}:{error.get('message') or error['code']}"
    if frozen.source_text != source_text or request['action'] != expected_action or request['error'] != expected_error[:1000]:
        raise StorageError('QUEUE_OUTCOME_PROVIDER_EVIDENCE_INVALID')
    return error


def _validate_outcome_current_source(db, item: dict) -> None:
    from ..database.repository import _localization_source_values
    from ..services.hashing import localization_source_hash
    row = db.execute('''SELECT p.name_es,es.name,es.cat1,es.cat2,es.spec,es.description,es.details
        FROM products p LEFT JOIN product_localizations es ON es.official_sku=p.official_sku AND es.language='es'
        WHERE p.official_sku=?''', (item['official_sku'],)).fetchone()
    if row is None or localization_source_hash(_localization_source_values(row[0], row[1:])) != item['source_hash']:
        raise StorageError('QUEUE_OUTCOME_OFFICIAL_SOURCE_CHANGED')


def _validate_outcome_qa(db, staging: BatchStagingManager, request: dict, artifacts: dict, *, restored=False) -> dict | None:
    """Recompute the worker's QA and verify a staged rejection matches it."""
    if request.get('cause') != 'QA_REJECTION':
        return None
    from .candidate_qa_evidence import evaluate_candidate
    _validate_outcome_current_source(db, request['item'])
    candidate = request.get('candidate_request')
    if (not isinstance(candidate, dict) or candidate.get('item') != request.get('item') or
        candidate.get('claim_task_id') != request.get('claim_task_id') or candidate.get('worker_id') != request.get('worker_id')):
        raise StorageError('QUEUE_OUTCOME_QA_EVIDENCE_INVALID')
    _validate_candidate_task(db, staging, candidate, artifacts, restored=restored)
    item = request['item']
    source = db.execute('''SELECT source_fields_json FROM translation_source_versions
        WHERE official_sku=? AND source_hash=? ORDER BY created_at DESC LIMIT 1''',
        (item['official_sku'], item['source_hash'])).fetchone()
    try:
        facts = json.loads(source[0])
    except (TypeError, ValueError, IndexError) as exc:
        raise StorageError('QUEUE_OUTCOME_QA_EVIDENCE_INVALID') from exc
    evidence = evaluate_candidate(_candidate_engine(candidate), {'sku':item['official_sku'], **facts},
                                  item['requested_fields'], candidate['target'], terminology=candidate['terminology'])
    qa, canonical = evidence['qa'], evidence['canonical']
    if canonical.get('status') == 'FAIL' and bool(canonical.get('runtime_blocking')):
        action, retry = 'BLOCK', False
        error = ';'.join(str(f.get('rule_id') or 'CANONICAL_QA') for f in canonical.get('findings', []))
    elif qa.get('status') != 'PASS':
        blocking = [f for f in qa.get('findings', []) if str(f.get('severity') or '').upper() in {'BLOCKER','ERROR'}]
        if blocking:
            action, retry = 'BLOCK', False
            error = ';'.join(str(f.get('rule_id') or 'QA_FAILURE') for f in blocking)
        else:
            action, retry, error = 'FAIL', True, 'QA_RETRY_REQUIRED'
    else:
        raise StorageError('QUEUE_OUTCOME_QA_NOT_REJECTED')
    if (request['action'], request['retry'], request['error']) != (action, retry, error[:1000]):
        raise StorageError('QUEUE_OUTCOME_QA_EVIDENCE_INVALID')
    return evidence


def _validate_restored_outcome_provider(db, staging: BatchStagingManager, payload: dict, batch) -> None:
    artifacts = {digest:batch.directory / attachment_filename(digest)
                 for digest in payload.get('outcome_artifacts') or []}
    error = _validate_outcome_provider(db, staging, payload['outcome_request'], artifacts)
    if error is not None and error.get('request_hash'):
        call_id = (payload.get('outcome_result') or {}).get('provider_call_id')
        row = db.execute('''SELECT request_hash,response_hash,source_hash,status,error_code
            FROM translation_provider_calls WHERE call_id=?''', (call_id,)).fetchone()
        if (row is None or tuple(row) != (str(error['request_hash']), error.get('response_hash'),
            payload['outcome_request']['item']['source_hash'], 'FAILED', str(error['code']))):
            raise StorageError('QUEUE_OUTCOME_PROVIDER_RESULT_MISMATCH')


def _validate_outcome_evidence(db, staging, request, artifacts, *, restored=False):
    if request.get('cause') == 'NO_RESOLUTION':
        from .no_resolution_evidence import validate_no_resolution
        return validate_no_resolution(db, staging, request, artifacts)
    return _validate_outcome_qa(db, staging, request, artifacts, restored=restored)


def _validate_candidate_task(db, staging: BatchStagingManager, request: dict, artifacts: dict, *, restored=False,
                             knowledge_cache: dict | None = None) -> None:
    if (not isinstance(request, dict) or not isinstance(request.get('item'), dict) or
        not isinstance(request.get('knowledge'), dict) or not isinstance(request.get('terminology'), list) or
        not isinstance(request.get('provider'), dict) or type(request['provider'].get('is_external')) is not bool or
        not isinstance(request.get('policy_version'), str) or not request['policy_version'] or
        not isinstance(request.get('target'), str) or not request['target'].strip() or
        not request.get('worker_id') or not request.get('claim_task_id')):
        raise StorageError('CANDIDATE_TASK_CONTEXT_INVALID')
    snapshot = request.get('knowledge_snapshot')
    if snapshot is not None:
        from .knowledge_snapshot_evidence import _knowledge_hash, load_knowledge_snapshot
        if (not isinstance(snapshot, dict) or snapshot.get('format') != 'ACTION_KNOWLEDGE_SNAPSHOT_V1' or
            not isinstance(snapshot.get('files'), list) or not snapshot.get('knowledge_sha256')):
            raise StorageError('CANDIDATE_KNOWLEDGE_SNAPSHOT_INVALID')
        cache_key = (snapshot['knowledge_sha256'], json.dumps(snapshot['files'], sort_keys=True, ensure_ascii=False),
                     id(request['knowledge']))
        if knowledge_cache is None or cache_key not in knowledge_cache:
            restored_knowledge = load_knowledge_snapshot(snapshot['files'], artifacts)
            if (restored_knowledge != request['knowledge'] or
                _knowledge_hash(restored_knowledge) != snapshot['knowledge_sha256']):
                raise StorageError('CANDIDATE_KNOWLEDGE_SNAPSHOT_MISMATCH')
            if knowledge_cache is not None:
                knowledge_cache[cache_key] = True
    batch = staging.read(request['claim_task_id'])
    payload = _json(batch.directory / 'payload.json')
    receipt_path = batch.directory / 'registry_committed.json'
    if not receipt_path.is_file() or receipt_path.is_symlink():
        raise StorageError('CANDIDATE_CLAIM_EVIDENCE_MISSING')
    receipt = _json(receipt_path)
    marker = db.execute('SELECT value FROM schema_metadata WHERE key=?', (_marker_key(request['claim_task_id']),)).fetchone()
    claim = payload.get('claim_request') or {}
    claimed = payload.get('claimed')
    if (batch.source_type != 'REGISTRY_APPROVAL_TASK' or payload.get('actor') != 'service:workflow-v2-queue-claim' or
        marker is None or json.loads(marker[0]) != receipt or receipt.get('task_id') != request['claim_task_id'] or
        receipt.get('database_id') != database_identity(db)['metadata'].get('database_id') or
        receipt.get('payload_hash') != batch.payload_hash or receipt.get('evidence_hash') != batch.evidence_hash or
        not isinstance(claimed, list) or claimed.count(request['item']) != 1 or
        claim.get('worker_id') != request['worker_id']):
        raise StorageError('CANDIDATE_CLAIM_EVIDENCE_INVALID')
    _validate_claim_request(db, staging, claim)
    item = request['item']
    if not restored:
        _validate_restored_claim(db, claim, [item])
    provider = request['provider']
    if provider['is_external']:
        from .provider_attempt_evidence import _digest
        from ..localization.providers.base import TranslationRequest
        intent_id, result_id = request.get('provider_intent_sha256'), request.get('provider_result_sha256')
        if not intent_id or not result_id or intent_id == result_id or intent_id not in artifacts or result_id not in artifacts:
            raise StorageError('CANDIDATE_PROVIDER_EVIDENCE_MISSING')
        paths = [Path(artifacts[intent_id]), Path(artifacts[result_id])]
        if any(not path.is_file() or path.is_symlink() or sha256_file(path) != digest
               for path, digest in zip(paths, (intent_id, result_id))):
            raise StorageError('CANDIDATE_PROVIDER_EVIDENCE_CHANGED')
        intent, result = (_json(path) for path in paths)
        binding, request_data, response = intent.get('binding') or {}, intent.get('request') or {}, result.get('result') or {}
        if (intent.get('format') != 'ACTION_PROVIDER_ATTEMPT_V1' or
            result.get('format') != 'ACTION_PROVIDER_ATTEMPT_RESULT_V1' or result.get('status') != 'SUCCESS' or
            binding.get('queue_id') != item.get('queue_id') or binding.get('claim_task_id') != request['claim_task_id'] or
            binding.get('claim_payload_hash') != batch.payload_hash or binding.get('database_id') != receipt['database_id'] or
            binding.get('source_commit_id') != claim.get('source_commit_id') or binding.get('phase') not in {'initial','repair'} or
            (snapshot is not None and binding.get('knowledge_sha256') != snapshot.get('knowledge_sha256')) or
            binding.get('attempt_number') != 1 or
            (binding.get('phase') == 'initial' and request_data.get('terms') != request['terminology']) or
            intent.get('attempt_id') != result.get('attempt_id') or intent.get('request_sha256') != _digest(request_data) or
            result.get('request_sha256') != intent.get('request_sha256') or result.get('result_sha256') != _digest(response) or
            request_data.get('sku') != item.get('official_sku') or request_data.get('source_hash') != item.get('source_hash') or
            request_data.get('requested_fields') != [item.get('requested_fields')] or
            response.get('source_hash') != item.get('source_hash') or response.get('provider') != provider.get('provider') or
            response.get('model') != provider.get('model') or response.get('request_hash') != provider.get('request_hash') or
            response.get('response_hash') != provider.get('response_hash') or
            response.get('request_id') != provider.get('request_id') or
            (response.get('usage') or {}) != (provider.get('usage') or {}) or
            int((response.get('usage') or {}).get('retry_count', 0) or 0) != int(provider.get('retry_count') or 0)):
            raise StorageError('CANDIDATE_PROVIDER_EVIDENCE_INVALID')
        source = db.execute('''SELECT source_fields_json FROM translation_source_versions
            WHERE official_sku=? AND source_hash=? ORDER BY created_at DESC LIMIT 1''',
            (item['official_sku'], item['source_hash'])).fetchone()
        fields = {'name':'name_es', 'cat1':'cat1_es', 'cat2':'cat2_es', 'spec':'spec_es',
                  'description':'desc_es', 'details':'details_es'}
        try:
            frozen = TranslationRequest(**request_data)
            source_values = json.loads(source[0])
            source_text = str(source_values.get(fields[item['requested_fields']]) or '')
        except (TypeError, ValueError, KeyError, IndexError) as exc:
            raise StorageError('CANDIDATE_PROVIDER_EVIDENCE_INVALID') from exc
        if frozen.source_text != source_text:
            raise StorageError('CANDIDATE_PROVIDER_EVIDENCE_INVALID')
        field = item['requested_fields']
        if binding['phase'] == 'repair':
            from .candidate_qa_evidence import replay_provider_repair
            first_intent_id = request.get('initial_provider_intent_sha256')
            first_result_id = request.get('initial_provider_result_sha256')
            if not first_intent_id or not first_result_id or first_intent_id not in artifacts or first_result_id not in artifacts:
                raise StorageError('CANDIDATE_PROVIDER_EVIDENCE_MISSING')
            first_paths = [Path(artifacts[first_intent_id]), Path(artifacts[first_result_id])]
            if any(not path.is_file() or path.is_symlink() or sha256_file(path) != digest
                   for path, digest in zip(first_paths, (first_intent_id, first_result_id))):
                raise StorageError('CANDIDATE_PROVIDER_EVIDENCE_CHANGED')
            first_intent, first_result = (_json(path) for path in first_paths)
            first_binding = first_intent.get('binding') or {}
            first_request, first_response = first_intent.get('request') or {}, first_result.get('result') or {}
            if (first_intent.get('format') != 'ACTION_PROVIDER_ATTEMPT_V1' or
                first_result.get('format') != 'ACTION_PROVIDER_ATTEMPT_RESULT_V1' or first_result.get('status') != 'SUCCESS' or
                first_intent.get('attempt_id') != first_result.get('attempt_id') or
                first_intent.get('request_sha256') != _digest(first_request) or
                first_result.get('request_sha256') != first_intent.get('request_sha256') or
                first_result.get('result_sha256') != _digest(first_response) or
                any(first_binding.get(key) != binding.get(key) for key in
                    ('queue_id','claim_task_id','claim_payload_hash','database_id','source_commit_id','claimed_at','knowledge_sha256')) or
                first_binding.get('phase') != 'initial' or first_binding.get('attempt_number') != 1 or
                first_request.get('sku') != item['official_sku'] or first_request.get('source_hash') != item['source_hash'] or
                first_request.get('requested_fields') != [field] or first_request.get('terms') != request['terminology'] or
                first_response.get('source_hash') != item['source_hash']):
                raise StorageError('CANDIDATE_PROVIDER_EVIDENCE_INVALID')
            try:
                first_frozen = TranslationRequest(**first_request)
            except TypeError as exc:
                raise StorageError('CANDIDATE_PROVIDER_EVIDENCE_INVALID') from exc
            if first_frozen.source_text != source_text:
                raise StorageError('CANDIDATE_PROVIDER_EVIDENCE_INVALID')
            replayed = replay_provider_repair(_candidate_engine(request), {'sku':item['official_sku'], **source_values}, field,
                initial_response=first_response, initial_terms=request['terminology'],
                repair_request=request_data, repair_response=response)
            expected = replayed['value']
        else:
            from ..localization.contracts import SourceFacts
            from ..localization.policy import strip_forbidden_display_tokens
            from ..localization.resolver import _repair_common_english_residuals
            source_facts = SourceFacts.from_record({'sku':item['official_sku'], **source_values})
            engine = _candidate_engine(request)
            display_tokens = [str(fact.source_text or '').strip() for fact in engine.generation_semantic_facts(source_facts)
                              if field == 'name' and fact.semantic_type in {'BRAND','IP_CHARACTER'} and
                              (not fact.source_field or fact.source_field == fields[field]) and str(fact.source_text or '').strip()]
            expected = _repair_common_english_residuals(str((response.get('fields') or {}).get(field) or ''), source_text, field)
            if display_tokens:
                expected = strip_forbidden_display_tokens(expected, display_tokens)
        if not expected or expected != request['target']:
            raise StorageError('CANDIDATE_TARGET_EVIDENCE_MISMATCH')
    elif request.get('provider_intent_sha256') or request.get('provider_result_sha256'):
        raise StorageError('CANDIDATE_PROVIDER_EVIDENCE_INVALID')
    else:
        from .local_resolution_evidence import validate_local_resolution
        if snapshot is None:
            raise StorageError('LOCAL_RESOLUTION_KNOWLEDGE_REQUIRED')
        validate_local_resolution(db, _candidate_engine(request), request)


def _validate_restored_candidate(db, request: dict, result: dict) -> None:
    from ..localization.hashes import value_hash
    from ..database.repository import _localization_source_values
    from ..services.hashing import localization_source_hash
    from .candidate_qa_evidence import evaluate_candidate, require_candidate_ready
    if not isinstance(result, dict) or not result.get('revision_id') or not isinstance(result.get('qa_evidence'), dict):
        raise StorageError('CANDIDATE_RESTORED_RESULT_INVALID')
    item = request['item']
    row = db.execute('''SELECT r.target_text,r.target_hash,r.source_hash,r.qa_status,r.canonical_qa_status,
        r.review_status,u.current_revision_id,s.source_fields_json,q.status
        FROM translation_revisions r JOIN translation_units u ON u.unit_id=r.unit_id
        JOIN translation_source_versions s ON s.source_version_id=u.source_version_id
        JOIN translation_queue q ON q.queue_id=? WHERE r.revision_id=?''',
        (item['queue_id'], result['revision_id'])).fetchone()
    if (row is None or row[0] != request['target'] or row[1] != value_hash(request['target']) or
        row[2] != item['source_hash'] or row[3] != 'PASS' or row[5] != 'PENDING' or
        row[6] != result['revision_id'] or row[8] != 'COMPLETED'):
        raise StorageError('CANDIDATE_RESTORED_RESULT_INVALID')
    facts = json.loads(row[7])
    official = db.execute('''SELECT p.name_es,es.name,es.cat1,es.cat2,es.spec,es.description,es.details
        FROM products p LEFT JOIN product_localizations es ON es.official_sku=p.official_sku AND es.language='es'
        WHERE p.official_sku=?''', (item['official_sku'],)).fetchone()
    if official is None or localization_source_hash(_localization_source_values(official[0], official[1:])) != item['source_hash']:
        raise StorageError('CANDIDATE_RESTORED_SOURCE_CHANGED')
    engine = _candidate_engine(request)
    evidence = evaluate_candidate(engine, {'sku':item['official_sku'], **facts}, item['requested_fields'],
                                  request['target'], terminology=request['terminology'])
    require_candidate_ready(evidence)
    if evidence != result['qa_evidence'] or row[4] != evidence['canonical'].get('status'):
        raise StorageError('CANDIDATE_RESTORED_QA_MISMATCH')


def _candidate_engine(request: dict):
    from ..localization.engine import LocalizationEngine
    from .knowledge_snapshot_evidence import thaw_knowledge
    knowledge = (thaw_knowledge(request['knowledge']) if request.get('knowledge_snapshot') is not None
                 else copy.deepcopy(request['knowledge']))
    if not isinstance(knowledge, dict):
        raise StorageError('CANDIDATE_KNOWLEDGE_SNAPSHOT_INVALID')
    return LocalizationEngine(knowledge=knowledge, policy_version=request['policy_version'])


def _expand_candidate_batch(batch: dict) -> list[dict]:
    if (not isinstance(batch, dict) or not isinstance(batch.get('candidates'), list) or
        not 1 <= len(batch['candidates']) <= 500 or not isinstance(batch.get('knowledge'), dict) or
        not isinstance(batch.get('knowledge_snapshot'), dict) or not batch.get('policy_version')):
        raise StorageError('CANDIDATE_BATCH_CONTEXT_INVALID')
    shared = {key:batch[key] for key in ('knowledge','knowledge_snapshot','policy_version')}
    requests, queue_ids, claim_ids = [], set(), set()
    for item in batch['candidates']:
        if (not isinstance(item, dict) or any(key in item for key in shared) or
            not isinstance(item.get('item'), dict) or not item['item'].get('queue_id') or not item.get('claim_task_id')):
            raise StorageError('CANDIDATE_BATCH_CONTEXT_INVALID')
        queue_id = item['item']['queue_id']
        if queue_id in queue_ids:
            raise StorageError('CANDIDATE_BATCH_DUPLICATE_QUEUE')
        queue_ids.add(queue_id)
        claim_ids.add(item['claim_task_id'])
        requests.append({**item, **shared})
    if len(claim_ids) != 1:
        raise StorageError('CANDIDATE_BATCH_CLAIM_MISMATCH')
    return requests


def _collect_provider_bundle(cfg, database: Path, attempt, knowledge_sha256: str) -> tuple[dict, dict]:
    """Collect selected provider evidence and, for repair, its initial attempt."""
    from .provider_attempt_evidence import provider_attempt_for_claim
    selected = attempt.export_evidence()
    binding = selected.get('binding') or {}
    if selected.get('status') != 'SUCCESS' or binding.get('knowledge_sha256') != knowledge_sha256:
        raise StorageError('CANDIDATE_PROVIDER_KNOWLEDGE_MISMATCH')
    def identify(evidence, prefix):
        files = evidence['attachments']
        intents = [digest for digest, path in files.items() if Path(path).name == 'intent.json']
        results = [digest for digest, path in files.items() if Path(path).name == 'result.json']
        if len(intents) != 1 or len(results) != 1:
            raise StorageError('CANDIDATE_PROVIDER_EVIDENCE_MISSING')
        return {prefix + 'intent_sha256':intents[0], prefix + 'result_sha256':results[0]}, files
    metadata, artifacts = identify(selected, 'provider_')
    if binding.get('phase') == 'repair':
        initial = provider_attempt_for_claim(cfg, database, attempt._provider,
            claim_task_id=binding['claim_task_id'], queue_id=binding['queue_id'],
            phase='initial', attempt_number=1, knowledge_sha256=knowledge_sha256).export_evidence()
        if initial.get('status') != 'SUCCESS':
            raise StorageError('CANDIDATE_PROVIDER_EVIDENCE_MISSING')
        extra, files = identify(initial, 'initial_provider_')
        metadata.update(extra)
        artifacts = {**artifacts, **files}
    elif binding.get('phase') != 'initial':
        raise StorageError('CANDIDATE_PROVIDER_EVIDENCE_INVALID')
    return metadata, artifacts


def apply_approval_task(manager: BackupManager, task_id: str, revision_ids: list[str], *, actor: str,
                        max_delta_bytes: int = 128 * 1024**2,
                        owner_edits: dict[str, dict] | None = None,
                        expected_target_hashes: dict[str, str] | None = None,
                        task_evidence: dict | None = None,
                        task_artifacts: dict[str, Path] | None = None,
                        delegated_grant: dict | None = None,
                        refresh_delegated_freshness: bool = False,
                        policy_decisions: list[dict] | None = None,
                        policy_context: dict | None = None,
                        ingest_request: dict | None = None,
                        claim_request: dict | None = None,
                        candidate_request: dict | None = None,
                        outcome_request: dict | None = None,
                        candidate_batch_request: dict | None = None) -> dict:
    """Stage one reviewed task before its single DB transaction commits."""
    if ((not revision_ids and ingest_request is None and claim_request is None and candidate_request is None and outcome_request is None and candidate_batch_request is None) or any(not isinstance(item, str) or not item for item in revision_ids) or
        len(set(revision_ids)) != len(revision_ids) or not isinstance(actor, str) or
        (delegated_grant is None and not actor.startswith('human:') and
         not (ingest_request is not None and actor == 'service:workflow-v2-source-ingest') and
         not (claim_request is not None and actor == 'service:workflow-v2-queue-claim') and
         not (candidate_request is not None and actor == 'service:workflow-v2-candidate') and
         not (outcome_request is not None and actor == 'service:workflow-v2-outcome') and
         not (candidate_batch_request is not None and actor == 'service:workflow-v2-candidate-batch'))):
        raise StorageError('REGISTRY_APPROVAL_REQUEST_INVALID')
    if candidate_batch_request is not None and (revision_ids or any(value is not None for value in
        (ingest_request, claim_request, candidate_request, outcome_request, policy_decisions, delegated_grant)) or
        actor != 'service:workflow-v2-candidate-batch'):
        raise StorageError('CANDIDATE_BATCH_TASK_INVALID')
    if ingest_request is not None and (revision_ids or policy_decisions is not None or delegated_grant is not None or
                                       actor != 'service:workflow-v2-source-ingest'):
        raise StorageError('REGISTRY_INGEST_TASK_INVALID')
    if claim_request is not None and (revision_ids or ingest_request is not None or policy_decisions is not None or
                                      candidate_request is not None or outcome_request is not None or delegated_grant is not None or actor != 'service:workflow-v2-queue-claim'):
        raise StorageError('REGISTRY_CLAIM_TASK_INVALID')
    if candidate_request is not None and (revision_ids or ingest_request is not None or claim_request is not None or
        outcome_request is not None or policy_decisions is not None or delegated_grant is not None or actor != 'service:workflow-v2-candidate'):
        raise StorageError('CANDIDATE_TASK_INVALID')
    if outcome_request is not None and (revision_ids or ingest_request is not None or claim_request is not None or
        candidate_request is not None or policy_decisions is not None or delegated_grant is not None or
        actor != 'service:workflow-v2-outcome'):
        raise StorageError('QUEUE_OUTCOME_TASK_INVALID')
    owner_edits = dict(owner_edits or {})
    expected_target_hashes = dict(expected_target_hashes or {})
    task_evidence = dict(task_evidence or {})
    task_artifacts = dict(task_artifacts or {})
    if ingest_request is not None and (owner_edits or expected_target_hashes or task_evidence or task_artifacts or
                                       refresh_delegated_freshness):
        raise StorageError('REGISTRY_INGEST_TASK_INVALID')
    if claim_request is not None and (owner_edits or expected_target_hashes or task_evidence or task_artifacts or
                                      refresh_delegated_freshness):
        raise StorageError('REGISTRY_CLAIM_TASK_INVALID')
    if candidate_request is not None and (owner_edits or expected_target_hashes or task_evidence or
                                         refresh_delegated_freshness):
        raise StorageError('CANDIDATE_TASK_INVALID')
    if outcome_request is not None and (owner_edits or expected_target_hashes or task_evidence or
                                       refresh_delegated_freshness):
        raise StorageError('QUEUE_OUTCOME_TASK_INVALID')
    if candidate_batch_request is not None and (owner_edits or expected_target_hashes or task_evidence or
                                                refresh_delegated_freshness):
        raise StorageError('CANDIDATE_BATCH_TASK_INVALID')
    if policy_decisions is not None:
        if (actor != 'human:workflow-v2-auto-policy' or delegated_grant is not None or owner_edits or
            not isinstance(policy_decisions, list) or not isinstance(policy_context, dict) or
            any(not isinstance(item, dict) for item in policy_decisions) or
            [item.get('revision_id') for item in policy_decisions] != revision_ids):
            raise StorageError('REGISTRY_POLICY_TASK_INVALID')
    if type(refresh_delegated_freshness) is not bool or (refresh_delegated_freshness and delegated_grant is None):
        raise StorageError('REGISTRY_APPROVAL_FRESHNESS_POLICY_INVALID')
    if delegated_grant is not None:
        from ..localization.delegated_approval import validate_delegation
        validate_delegation(delegated_grant, actor)
        if owner_edits:
            raise StorageError('REGISTRY_APPROVAL_DELEGATED_EDIT_FORBIDDEN')
        for revision_id in revision_ids:
            review = delegated_grant['reviews'].get(revision_id)
            if not isinstance(review, dict) or not review.get('evidence_sha256') or not review.get('evidence_ref'):
                raise StorageError('REGISTRY_APPROVAL_DELEGATED_EVIDENCE_MISSING')
            task_artifacts[review['evidence_sha256']] = Path(review['evidence_ref'])
    if set(expected_target_hashes) - set(revision_ids):
        raise StorageError('REGISTRY_APPROVAL_TARGET_SCOPE_INVALID')
    if (set(owner_edits) - set(revision_ids) or any(
        not isinstance(value, dict) or not isinstance(value.get('target_text'), str) or
        not value['target_text'].strip() for value in owner_edits.values())):
        raise StorageError('REGISTRY_APPROVAL_EDIT_INVALID')
    key = _marker_key(task_id)
    registry = LocalizationRegistry(manager.source, role='PRIMARY')
    staging = BatchStagingManager(manager.root / 'registry_tasks')
    with _exclusive_lock(manager.root / 'locks' / 'backup.lock'):
        if (staging._directory(task_id) / 'registry_committed.json').exists():
            raise StorageError('REGISTRY_APPROVAL_PRIOR_RECEIPT_REQUIRES_RECONCILE')
        ids = manager._current()
        if not ids:
            raise StorageError('REGISTRY_APPROVAL_BACKUP_REQUIRED')
        backup = manager.verify(ids[0])
        with connect(manager.source) as db:
            db.execute('BEGIN IMMEDIATE')
            identity = database_identity(db)
            if identity['metadata'].get('database_id') != backup['database_id'] or not identity['commit_id']:
                raise StorageError('REGISTRY_APPROVAL_IDENTITY_MISMATCH')
            if db.execute('SELECT 1 FROM schema_metadata WHERE key=?', (key,)).fetchone():
                raise StorageError('REGISTRY_APPROVAL_TASK_ALREADY_EXISTS')
            prior_seq = db.execute("SELECT value FROM schema_metadata WHERE key='registry_approval_sequence'").fetchone()
            try:
                sequence = int(prior_seq[0]) + 1 if prior_seq else 1
            except (ValueError, TypeError) as exc:
                raise StorageError('REGISTRY_APPROVAL_SEQUENCE_INVALID') from exc
            if sequence < 1:
                raise StorageError('REGISTRY_APPROVAL_SEQUENCE_INVALID')
            from .registry_state_fingerprint import registry_state_fingerprint
            prepared_prestate = registry_state_fingerprint(db)
            verified = []
            approved_ids = {}
            for index, revision_id in enumerate(revision_ids):
                if policy_decisions is not None:
                    from .registry_policy_gate import validate_policy_decision
                    decision = policy_decisions[index]
                    check = validate_policy_decision(db, decision, policy_context)
                    registry.record_policy_decision(revision_id, decision=check['decision'],
                        policy_id=decision['policy_id'], policy_version=decision['policy_version'],
                        evidence={'sku':check['sku'], 'field':check['field'], 'source_hash':check['source_hash'],
                                  'qa_status':decision['qa_status'], 'canonical_qa_status':decision['canonical_qa_status'],
                                  'review_status':check['review_status'], 'decision_id':decision['decision_id']}, transaction=db)
                    if check['decision'] == 'AUTO_VALIDATED':
                        if not registry.approve_revision(revision_id, actor=actor, transaction=db):
                            raise StorageError('REGISTRY_APPROVAL_QA_BLOCKED:' + revision_id)
                        approved_ids[revision_id] = revision_id
                    verified.append(check)
                    continue
                if refresh_delegated_freshness:
                    registry.restore_unit_freshness_delegated(revision_id, actor=actor, grant=delegated_grant,
                                                              transaction=db)
                row = db.execute('''SELECT r.source_hash,r.target_hash,u.current_revision_id,u.freshness_status,
                    s.source_hash,s.official_sku,u.field_name,u.unit_id,r.target_text,r.qa_status,
                    r.canonical_qa_status,r.review_status FROM translation_revisions r
                    JOIN translation_units u ON u.unit_id=r.unit_id
                    JOIN translation_source_versions s ON s.source_version_id=u.source_version_id
                    WHERE r.revision_id=?''', (revision_id,)).fetchone()
                if (row is None or not row[0] or row[0] != row[4] or row[2] != revision_id or
                    str(row[3]).upper() != 'FRESH'):
                    raise StorageError('REGISTRY_APPROVAL_SOURCE_NOT_CURRENT:' + revision_id)
                if revision_id in expected_target_hashes and row[1] != expected_target_hashes[revision_id]:
                    raise StorageError('REGISTRY_APPROVAL_TARGET_CHANGED:' + revision_id)
                from ..database.repository import _localization_source_values
                from ..services.hashing import localization_source_hash
                official = db.execute('''SELECT p.name_es,es.name,es.cat1,es.cat2,es.spec,es.description,es.details
                    FROM products p LEFT JOIN product_localizations es
                    ON es.official_sku=p.official_sku AND es.language='es' WHERE p.official_sku=?''', (row[5],)).fetchone()
                if (official is None or
                    localization_source_hash(_localization_source_values(official[0], official[1:])) != row[0]):
                    raise StorageError('REGISTRY_APPROVAL_OFFICIAL_SOURCE_CHANGED:' + revision_id)
                if (str(row[9]).upper() != 'PASS' or str(row[10] or 'NOT_RUN').upper() not in {'PASS','NOT_REQUIRED'} or
                    str(row[11]).upper() in {'REJECTED','SUPERSEDED','STALE'} or
                    db.execute("SELECT COUNT(*) FROM translation_qa_findings WHERE revision_id=? AND status='OPEN' AND severity IN ('BLOCKER','ERROR','HIGH')", (revision_id,)).fetchone()[0]):
                    raise StorageError('REGISTRY_APPROVAL_QA_BLOCKED:' + revision_id)
                approved_id = revision_id
                edit = owner_edits.get(revision_id)
                if edit is not None and edit['target_text'] != row[8]:
                    from ..localization.hashes import value_hash
                    if str(row[11]).upper() in {'APPROVED','HUMAN_REVIEWED','LOCKED'}:
                        raise StorageError('REGISTRY_APPROVAL_EDIT_ALREADY_APPROVED:' + revision_id)
                    digest = value_hash(edit['target_text'])
                    approved_id = registry.record_revision(unit_id=row[7], target_text=edit['target_text'],
                        provider=actor, model='owner-approval', request_hash=digest, response_hash=digest,
                        source_hash=row[0], parent_revision_id=revision_id,
                        repair_reason='WORKFLOW_V2_OWNER_REVIEW_APPROVAL', qa_status='PASS',
                        canonical_qa_status='NOT_REQUIRED', provenance={'owner_decision':'EDIT_AND_APPROVE',
                        'owner_note':str(edit.get('owner_note') or ''), 'reviewed_revision_id':revision_id,
                        'review_artifact':str(edit.get('review_artifact') or '')}, transaction=db)
                if delegated_grant is not None:
                    approval = registry.approve_revision_delegated(approved_id, actor=actor,
                        grant=delegated_grant, transaction=db)
                    if approval['status'] not in {'APPROVED', 'ALREADY_APPROVED'}:
                        raise StorageError('REGISTRY_APPROVAL_QA_BLOCKED:' + revision_id)
                elif not registry.approve_revision(approved_id, actor=actor, transaction=db):
                    raise StorageError('REGISTRY_APPROVAL_QA_BLOCKED:' + revision_id)
                approved_ids[revision_id] = approved_id
                verified.append({'revision_id':revision_id, 'approved_revision_id':approved_id,
                                 'source_hash':row[0], 'target_hash':row[1],
                                 'sku':row[5], 'field_name':row[6], 'freshness':'FRESH'})
            ingest_result = None
            if ingest_request is not None:
                _validate_ingest_source(db, ingest_request)
                ingest_result = registry.ingest_records(ingest_request['records'],
                    source_run_id=ingest_request['source_run_id'], observed_at=ingest_request['observed_at'],
                    transaction=db)
            claimed = None
            if claim_request is not None:
                _validate_claim_request(db, staging, claim_request)
                if db.execute(
                    "SELECT 1 FROM translation_queue WHERE run_id=? AND status='CLAIMED' LIMIT 1",
                    (claim_request['source_run_id'],),
                ).fetchone():
                    raise StorageError('REGISTRY_CLAIM_EXISTING_WORK_REQUIRES_RECEIPT')
                claimed = registry.claim_queue(limit=claim_request['limit'], worker_id=claim_request['worker_id'],
                    run_id=claim_request['source_run_id'], transaction=db)
            candidate_result = None
            if candidate_request is not None:
                from .candidate_transaction import commit_candidate_in_transaction
                _validate_candidate_task(db, staging, candidate_request, task_artifacts)
                engine = _candidate_engine(candidate_request)
                candidate_result = commit_candidate_in_transaction(db, registry, engine,
                    item=candidate_request['item'], worker_id=candidate_request['worker_id'],
                    target=candidate_request['target'], provider=candidate_request['provider'],
                    terminology=candidate_request['terminology'])
            candidate_batch_results = None
            if candidate_batch_request is not None:
                from .candidate_transaction import commit_candidate_in_transaction
                requests = _expand_candidate_batch(candidate_batch_request)
                candidate_batch_results = []
                knowledge_cache = {}
                for candidate in requests:
                    _validate_candidate_task(db, staging, candidate, task_artifacts, knowledge_cache=knowledge_cache)
                    candidate_batch_results.append(commit_candidate_in_transaction(db, registry, _candidate_engine(candidate),
                        item=candidate['item'], worker_id=candidate['worker_id'], target=candidate['target'],
                        provider=candidate['provider'], terminology=candidate['terminology']))
            outcome_result = None
            if outcome_request is not None:
                _validate_outcome_claim(db, staging, outcome_request)
                provider_error = _validate_outcome_provider(db, staging, outcome_request, task_artifacts)
                outcome_qa = _validate_outcome_evidence(db, staging, outcome_request, task_artifacts)
                provider_call_id = None
                if provider_error is not None and provider_error.get('request_hash'):
                    provider_call_id = registry.record_provider_call(
                        provider=str(provider_error.get('provider') or 'unknown'),
                        model=str(provider_error.get('model') or 'unknown'),
                        request_hash=str(provider_error['request_hash']),
                        response_hash=provider_error.get('response_hash'),
                        source_hash=outcome_request['item']['source_hash'], status='FAILED',
                        usage=provider_error.get('usage') or {}, request_id=provider_error.get('request_id'),
                        latency_ms=provider_error.get('latency_ms'), retry_count=int(provider_error.get('retry_count') or 0),
                        error_code=str(provider_error['code']), transaction=db)
                queue_id = outcome_request['item']['queue_id']
                if outcome_request['action'] == 'BLOCK':
                    changed = registry.block_queue(queue_id, outcome_request['error'], transaction=db)
                else:
                    changed = registry.fail_queue(queue_id, outcome_request['error'], retry=outcome_request['retry'], transaction=db)
                if not changed:
                    raise StorageError('QUEUE_OUTCOME_QUEUE_CHANGED')
                row = db.execute('SELECT status,retry_count FROM translation_queue WHERE queue_id=?', (queue_id,)).fetchone()
                outcome_result = {'status':row[0], 'retry_count':int(row[1] or 0), 'provider_call_id':provider_call_id,
                                  'qa_evidence':outcome_qa}
                _validate_restored_outcome(db, outcome_request, outcome_result)
            with tempfile.TemporaryDirectory(prefix='action-registry-approval-') as scratch:
                delta_path = Path(scratch) / 'delta.jsonl'
                with read_database(manager._paths(ids[0])[1], immutable=True) as base:
                    base.execute('BEGIN')
                    delta = write_registry_delta(base, db, delta_path, max_bytes=max_delta_bytes)
                    covered_row = base.execute("SELECT value FROM schema_metadata WHERE key='registry_approval_sequence'").fetchone()
                    covered_sequence = int(covered_row[0]) if covered_row else 0
                if covered_sequence > sequence - 1:
                    raise StorageError('REGISTRY_APPROVAL_BACKUP_SEQUENCE_INVALID')
                backup_head_changed = backup['latest_commit_id'] != identity['commit_id']
                # With a newer business HEAD, recovery replays the intervening
                # business commits before this task. Verify the registry state
                # seen by this transaction, not the earlier backup state.
                intermediate = (prepared_prestate if backup_head_changed else
                                delta['base'] if covered_sequence == sequence - 1 else None)
                if intermediate is None:
                    prior = [json.loads(row[0]) for row in db.execute(
                        "SELECT value FROM schema_metadata WHERE key LIKE 'registry_approval_task:%'")]
                    previous = next((item for item in prior if item.get('sequence') == sequence - 1), None)
                    if previous is not None and previous.get('base_commit_id') == identity['commit_id']:
                        prior_batch = staging.read(previous['task_id'])
                        prior_receipt = _json(prior_batch.directory / 'registry_committed.json')
                        prior_payload = _json(prior_batch.directory / 'payload.json')
                        if (prior_receipt != previous or prior_batch.payload_hash != previous['payload_hash'] or
                            prior_batch.evidence_hash != previous['evidence_hash']):
                            raise StorageError('REGISTRY_APPROVAL_PREDECESSOR_MISMATCH')
                        previous_delta = prior_batch.directory / attachment_filename(prior_payload['delta']['sha256'])
                        with previous_delta.open('r', encoding='utf8') as stream:
                            intermediate = json.loads(next(stream))['target']
                descriptor = {'sha256': delta['sha256'], 'size_bytes': delta['size_bytes'],
                              'base_backup_id': ids[0], 'base_backup_sha256': backup['file_sha256'],
                              'intermediate_fingerprint':intermediate}
                batch = staging.stage(batch_id=task_id, source_type='REGISTRY_APPROVAL_TASK',
                    base_commit_id=identity['commit_id'],
                    payload={'task_id':task_id, 'revision_ids':revision_ids, 'actor':actor,
                             'owner_edits':owner_edits, 'expected_target_hashes':expected_target_hashes,
                             'task_evidence':task_evidence, 'delegated_grant':delegated_grant,
                             'refresh_delegated_freshness':refresh_delegated_freshness,
                             'policy_decisions':policy_decisions, 'policy_context':policy_context,
                             'ingest_request':ingest_request, 'ingest_result':ingest_result,
                             'claim_request':claim_request, 'claimed':claimed,
                             'candidate_request':candidate_request, 'candidate_result':candidate_result,
                             'candidate_batch_request':candidate_batch_request, 'candidate_batch_results':candidate_batch_results,
                             'outcome_request':outcome_request, 'outcome_result':outcome_result,
                             'outcome_artifacts':sorted(task_artifacts) if outcome_request is not None else [],
                             'prepared_prestate':prepared_prestate, 'prepared_prior_sequence':sequence - 1,
                             'candidate_artifacts':sorted(task_artifacts), 'delta':descriptor},
                    qa_evidence={'state':'PASS', 'original_approval_gates':'RECHECKED_IN_TRANSACTION',
                                 'verified_revisions':verified},
                    source_manifest={'backup_id':ids[0], 'backup_sha256':backup['file_sha256']},
                    attachments={**task_artifacts, delta['sha256']:delta_path})
            marker = {'format':'ACTION_REGISTRY_APPROVAL_COMMIT_V1', 'task_id':task_id,
                      'database_id':backup['database_id'], 'base_commit_id':identity['commit_id'],
                      'payload_hash':batch.payload_hash, 'evidence_hash':batch.evidence_hash,
                      'sequence':sequence}
            db.execute('INSERT INTO schema_metadata(key,value) VALUES(?,?)',
                       (key, json.dumps(marker, sort_keys=True)))
            db.execute("INSERT INTO schema_metadata(key,value) VALUES('registry_approval_sequence',?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(sequence),))
            db.commit()
        try:
            _publish_json(batch.directory / 'registry_committed.json', marker)
            status = 'COMMITTED'
        except OSError:
            # The SQL transaction succeeded; never tell callers to rerun it.
            status = 'COMMITTED_RECEIPT_PENDING'
    registry.close()
    return {'status':status, 'approved_revision_ids':approved_ids, 'ingest_result':ingest_result,
            'claimed':claimed, 'candidate_result':candidate_result, 'candidate_batch_results':candidate_batch_results,
            'outcome_result':outcome_result, **marker}


def restore_approval_task(candidate: Path, staging: BatchStagingManager, task_id: str, *,
                          primary: Path, restore_root: Path) -> dict:
    """Replay a confirmed approval onto an isolated candidate with matching HEAD."""
    candidate, primary, root = Path(candidate).resolve(), Path(primary).resolve(), Path(restore_root).resolve()
    if (not root.is_dir() or not candidate.is_file() or not candidate.is_relative_to(root) or candidate == primary or
        (primary.exists() and os.path.samefile(candidate, primary))):
        raise StorageError('REGISTRY_APPROVAL_RESTORE_TARGET_UNSAFE')
    batch = staging.read(task_id)
    marker = _json(batch.directory / 'registry_committed.json')
    payload = _json(batch.directory / 'payload.json')
    key = _marker_key(task_id)
    if (batch.source_type != 'REGISTRY_APPROVAL_TASK' or marker.get('format') != 'ACTION_REGISTRY_APPROVAL_COMMIT_V1' or
        marker.get('task_id') != task_id or marker.get('base_commit_id') != batch.base_commit_id or
        marker.get('payload_hash') != batch.payload_hash or marker.get('evidence_hash') != batch.evidence_hash or
        type(marker.get('sequence')) is not int or marker['sequence'] < 1):
        raise StorageError('REGISTRY_APPROVAL_RECEIPT_MISMATCH')
    descriptor = payload['delta']
    delta_path = batch.directory / attachment_filename(descriptor['sha256'])
    if not delta_path.is_file() or delta_path.stat().st_size != descriptor['size_bytes']:
        raise StorageError('REGISTRY_APPROVAL_DELTA_MISSING')
    grant = payload.get('delegated_grant')
    evidence_copies = {}
    if grant is not None:
        from ..localization.delegated_approval import validate_delegation
        validate_delegation(grant, payload['actor'])
        evidence_copies = {grant['reviews'][revision]['evidence_sha256']:
            batch.directory / attachment_filename(grant['reviews'][revision]['evidence_sha256'])
            for revision in payload['revision_ids']}
    with connect(Path(candidate)) as db:
        db.execute('BEGIN IMMEDIATE')
        identity = database_identity(db)
        if (identity['metadata'].get('database_id') != marker['database_id'] or
            identity['commit_id'] != marker['base_commit_id']):
            raise StorageError('REGISTRY_APPROVAL_RESTORE_IDENTITY_MISMATCH')
        existing = db.execute('SELECT value FROM schema_metadata WHERE key=?', (key,)).fetchone()
        if existing:
            if json.loads(existing[0]) != marker:
                raise StorageError('REGISTRY_APPROVAL_RESTORE_MARKER_CONFLICT')
            from .registry_state_fingerprint import registry_state_fingerprint
            with delta_path.open('r', encoding='utf8') as stream:
                header = json.loads(next(stream))
            if registry_state_fingerprint(db) != header.get('target'):
                raise StorageError('REGISTRY_APPROVAL_RESTORE_STATE_MISMATCH')
            return {'status':'ALREADY_RESTORED', **marker}
        previous = db.execute("SELECT value FROM schema_metadata WHERE key='registry_approval_sequence'").fetchone()
        try:
            next_sequence = int(previous[0]) + 1 if previous else 1
        except (ValueError, TypeError) as exc:
            raise StorageError('REGISTRY_APPROVAL_SEQUENCE_INVALID') from exc
        if marker['sequence'] != next_sequence:
            raise StorageError('REGISTRY_APPROVAL_SEQUENCE_GAP')
        apply_registry_delta(db, delta_path, expected_sha256=descriptor['sha256'],
                             intermediate_fingerprint=descriptor.get('intermediate_fingerprint'))
        if grant is not None:
            from ..localization.delegated_approval import validate_delegated_revision
            for revision_id in payload['revision_ids']:
                validate_delegated_revision(db, grant, actor=payload['actor'], revision_id=revision_id,
                                            evidence_copies=evidence_copies)
        elif payload.get('policy_decisions') is None and payload.get('revision_ids'):
            from .owner_approval_evidence import validate_owner_approval
            validate_owner_approval(db, payload, _json(batch.directory / 'qa_evidence.json'), restored=True)
        if payload.get('policy_decisions') is not None:
            from .registry_policy_gate import verify_restored_policy_result
            for decision in payload['policy_decisions']:
                verify_restored_policy_result(db, decision, payload.get('policy_context') or {})
        if payload.get('ingest_request') is not None:
            _validate_ingest_source(db, payload['ingest_request'], restored=True)
        if payload.get('claim_request') is not None:
            _validate_claim_request(db, staging, payload['claim_request'])
            _validate_restored_claim(db, payload['claim_request'], payload.get('claimed'))
        if payload.get('candidate_request') is not None:
            artifacts = {digest:batch.directory / attachment_filename(digest)
                         for digest in payload.get('candidate_artifacts') or []}
            _validate_candidate_task(db, staging, payload['candidate_request'], artifacts, restored=True)
            _validate_restored_candidate(db, payload['candidate_request'], payload.get('candidate_result'))
        if payload.get('candidate_batch_request') is not None:
            artifacts = {digest:batch.directory / attachment_filename(digest)
                         for digest in payload.get('candidate_artifacts') or []}
            requests = _expand_candidate_batch(payload['candidate_batch_request'])
            results = payload.get('candidate_batch_results')
            if not isinstance(results, list) or len(results) != len(requests):
                raise StorageError('CANDIDATE_BATCH_RESULT_INVALID')
            knowledge_cache = {}
            for request, result in zip(requests, results):
                _validate_candidate_task(db, staging, request, artifacts, restored=True, knowledge_cache=knowledge_cache)
                _validate_restored_candidate(db, request, result)
        if payload.get('outcome_request') is not None:
            _validate_outcome_claim(db, staging, payload['outcome_request'], restored=True)
            _validate_restored_outcome(db, payload['outcome_request'], payload.get('outcome_result'))
            _validate_restored_outcome_provider(db, staging, payload, batch)
            outcome_artifacts = {digest:batch.directory / attachment_filename(digest)
                                 for digest in payload.get('outcome_artifacts') or []}
            qa = _validate_outcome_evidence(db, staging, payload['outcome_request'], outcome_artifacts, restored=True)
            if qa != (payload.get('outcome_result') or {}).get('qa_evidence'):
                raise StorageError('QUEUE_OUTCOME_QA_RESTORED_MISMATCH')
        db.execute('INSERT INTO schema_metadata(key,value) VALUES(?,?)', (key, json.dumps(marker, sort_keys=True)))
        db.execute("INSERT INTO schema_metadata(key,value) VALUES('registry_approval_sequence',?) "
                   "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(marker['sequence']),))
    return {'status':'RESTORED', **marker}


def reconcile_approval_receipt(manager: BackupManager, task_id: str) -> dict:
    """Publish an interrupted receipt only from the still-readable primary marker."""
    staging = BatchStagingManager(manager.root / 'registry_tasks')
    from .registry_covered_task import read_existing_registry_task
    batch = read_existing_registry_task(manager, staging, task_id)
    with _exclusive_lock(manager.root / 'locks' / 'backup.lock'):
        with read_database(manager.source) as db:
            identity = database_identity(db)
            row = db.execute('SELECT value FROM schema_metadata WHERE key=?', (_marker_key(task_id),)).fetchone()
        if row is None:
            raise StorageError('REGISTRY_APPROVAL_COMMIT_NOT_PROVEN')
        marker = json.loads(row[0])
        if (marker.get('format') != 'ACTION_REGISTRY_APPROVAL_COMMIT_V1' or marker.get('task_id') != task_id or
            marker.get('database_id') != identity['metadata'].get('database_id') or
            marker.get('base_commit_id') != batch.base_commit_id or marker.get('payload_hash') != batch.payload_hash or
            marker.get('evidence_hash') != batch.evidence_hash or type(marker.get('sequence')) is not int or
            marker['sequence'] < 1):
            raise StorageError('REGISTRY_APPROVAL_COMMIT_MARKER_MISMATCH')
        receipt = batch.directory / 'registry_committed.json'
        if receipt.exists():
            if _json(receipt) != marker:
                raise StorageError('REGISTRY_APPROVAL_RECEIPT_MISMATCH')
        else:
            _publish_json(receipt, marker)
    return {'status':'RECONCILED', **marker}


def resume_delegated_approval_task(manager: BackupManager, task_id: str, revision_ids: list[str], *,
                                   actor: str, grant: dict, refresh_freshness: bool = False) -> dict:
    """Reconcile an existing exact delegated task without repeating approval."""
    from ..localization.delegated_approval import validate_delegation, validate_delegated_revision
    validate_delegation(grant, actor)
    staging = BatchStagingManager(manager.root / 'registry_tasks')
    batch = staging.read(task_id)
    payload = _json(batch.directory / 'payload.json')
    if (payload.get('revision_ids') != revision_ids or payload.get('actor') != actor or
        payload.get('delegated_grant') != grant or payload.get('refresh_delegated_freshness') != refresh_freshness):
        raise StorageError('REGISTRY_APPROVAL_RESUME_SCOPE_CHANGED')
    with read_database(manager.source) as db:
        committed = db.execute('SELECT 1 FROM schema_metadata WHERE key=?', (_marker_key(task_id),)).fetchone()
    if committed is None:
        return resume_prepared_delegated(manager, task_id)
    reconciled = reconcile_approval_receipt(manager, task_id)
    copies = {grant['reviews'][revision]['evidence_sha256']:
              batch.directory / attachment_filename(grant['reviews'][revision]['evidence_sha256'])
              for revision in revision_ids}
    with read_database(manager.source) as db:
        for revision in revision_ids:
            validate_delegated_revision(db, grant, actor=actor, revision_id=revision, evidence_copies=copies)
    return {**reconciled, 'status':'ALREADY_COMMITTED'}


def run_configured_delegated_task(cfg, database: Path, task_id: str, revision_ids: list[str], *,
                                  actor: str, grant: dict, refresh_freshness: bool = False) -> dict:
    """Run or reconcile an explicitly granted task under the configured V1 archive."""
    from .batch_staging import staging_from_config
    policy = cfg.get('sqlite_backup_v1') or {}
    if policy.get('exact_daily_replay') is not True:
        raise StorageError('REGISTRY_APPROVAL_EXACT_POLICY_REQUIRED')
    staging = staging_from_config(cfg, Path(database))
    if staging is None:
        raise StorageError('REGISTRY_APPROVAL_BACKUP_REQUIRED')
    manager = BackupManager(Path(database), staging.root.parent, keep=policy.get('keep_latest', 1),
                            max_seconds=policy.get('max_copy_seconds', 900),
                            reserve_bytes=policy.get('reserve_bytes', 64 * 1024**2))
    tasks = BatchStagingManager(manager.root / 'registry_tasks')
    if tasks._directory(task_id).exists():
        return resume_delegated_approval_task(manager, task_id, revision_ids, actor=actor, grant=grant,
                                              refresh_freshness=refresh_freshness)
    return apply_approval_task(manager, task_id, revision_ids, actor=actor, delegated_grant=grant,
        refresh_delegated_freshness=refresh_freshness,
        max_delta_bytes=policy.get('max_registry_delta_bytes', 128 * 1024**2))


def run_configured_policy_task(cfg, database: Path, task_id: str, decisions: list[dict], *, context: dict) -> dict:
    """Commit, or reconcile, one exact low-risk policy task without re-approving it."""
    from .batch_staging import staging_from_config
    from .registry_policy_gate import verify_restored_policy_result
    policy = cfg.get('sqlite_backup_v1') or {}
    if policy.get('exact_daily_replay') is not True:
        raise StorageError('REGISTRY_APPROVAL_EXACT_POLICY_REQUIRED')
    staging = staging_from_config(cfg, Path(database))
    if staging is None:
        raise StorageError('REGISTRY_APPROVAL_BACKUP_REQUIRED')
    manager = BackupManager(Path(database), staging.root.parent, keep=policy.get('keep_latest', 1),
                            max_seconds=policy.get('max_copy_seconds', 900),
                            reserve_bytes=policy.get('reserve_bytes', 64 * 1024**2))
    tasks = BatchStagingManager(manager.root / 'registry_tasks')
    revision_ids = [item.get('revision_id') for item in decisions]
    if not tasks._directory(task_id).exists():
        return apply_approval_task(manager, task_id, revision_ids, actor='human:workflow-v2-auto-policy',
            policy_decisions=decisions, policy_context=context,
            max_delta_bytes=policy.get('max_registry_delta_bytes', 128 * 1024**2))
    batch = tasks.read(task_id)
    payload = _json(batch.directory / 'payload.json')
    original = payload.get('policy_decisions')
    # Approval changes review_status; compare immutable inputs and then verify
    # the original decision against the persisted policy event and current DB.
    keys = ('revision_id', 'unit_id', 'sku', 'field', 'source_hash', 'target_hash',
            'qa_status', 'canonical_qa_status', 'policy_id', 'policy_version', 'decision_id')
    if (payload.get('actor') != 'human:workflow-v2-auto-policy' or
        payload.get('revision_ids') != revision_ids or payload.get('policy_context') != context or
        not isinstance(original, list) or len(original) != len(decisions) or
        any(any(a.get(key) != b.get(key) for key in keys) for a, b in zip(original, decisions))):
        raise StorageError('REGISTRY_POLICY_RESUME_SCOPE_CHANGED')
    changes = {(a.get('decision'), b.get('decision')) for a, b in zip(original, decisions)
               if a.get('decision') != b.get('decision')}
    if changes - {('AUTO_VALIDATED', 'HUMAN_APPROVED'), ('REVIEW_REQUIRED', 'HUMAN_APPROVED')}:
        raise StorageError('REGISTRY_POLICY_RESUME_DECISION_CHANGED')
    with read_database(manager.source) as db:
        committed = db.execute('SELECT 1 FROM schema_metadata WHERE key=?', (_marker_key(task_id),)).fetchone()
    if committed is None:
        if changes:
            raise StorageError('REGISTRY_POLICY_PREPARED_DECISION_CHANGED')
        return resume_prepared_policy(manager, task_id)
    if ('REVIEW_REQUIRED', 'HUMAN_APPROVED') in changes:
        # A later human approval is a new policy evaluation, not a replay of
        # the previously review-required decision. Bind it to an immutable ID.
        reconcile_approval_receipt(manager, task_id)
        digest = hashlib.sha256(json.dumps(decisions, sort_keys=True, ensure_ascii=False,
                                         separators=(',', ':')).encode('utf8')).hexdigest()
        next_id = 'policy-reevaluation-' + hashlib.sha256((task_id + digest).encode()).hexdigest()
        return run_configured_policy_task(cfg, database, next_id, decisions, context=context)
    with read_database(manager.source) as db:
        db.execute('BEGIN')
        for decision in original:
            verify_restored_policy_result(db, decision, context)
    reconciled = reconcile_approval_receipt(manager, task_id)
    return {**reconciled, 'status':'ALREADY_COMMITTED', 'policy_decisions':original}


def run_configured_ingest_task(cfg, database: Path, task_id: str, request: dict) -> dict:
    """Commit one source-ingestion checkpoint or reconcile an exact retry."""
    from .batch_staging import staging_from_config
    policy = cfg.get('sqlite_backup_v1') or {}
    if policy.get('exact_daily_replay') is not True:
        raise StorageError('REGISTRY_INGEST_EXACT_POLICY_REQUIRED')
    if not isinstance(request, dict) or not request.get('fact_commit_id'):
        raise StorageError('REGISTRY_INGEST_COMMITTED_BINDING_REQUIRED')
    staging = staging_from_config(cfg, Path(database))
    if staging is None:
        raise StorageError('REGISTRY_INGEST_BACKUP_REQUIRED')
    manager = BackupManager(Path(database), staging.root.parent, keep=policy.get('keep_latest', 1),
                            max_seconds=policy.get('max_copy_seconds', 900),
                            reserve_bytes=policy.get('reserve_bytes', 64 * 1024**2))
    tasks = BatchStagingManager(manager.root / 'registry_tasks')
    if not tasks._directory(task_id).exists():
        return apply_approval_task(manager, task_id, [], actor='service:workflow-v2-source-ingest',
                                   ingest_request=request,
                                   max_delta_bytes=policy.get('max_registry_delta_bytes', 128 * 1024**2))
    batch = tasks.read(task_id)
    payload = _json(batch.directory / 'payload.json')
    if (payload.get('actor') != 'service:workflow-v2-source-ingest' or payload.get('revision_ids') != [] or
        payload.get('ingest_request') != request or not isinstance(payload.get('ingest_result'), dict)):
        raise StorageError('REGISTRY_INGEST_RESUME_SCOPE_CHANGED')
    with read_database(manager.source) as db:
        committed = db.execute('SELECT 1 FROM schema_metadata WHERE key=?', (_marker_key(task_id),)).fetchone()
    if committed is None:
        return resume_prepared_ingest_or_claim(manager, task_id, expected_kind='ingest')
    with read_database(manager.source) as db:
        db.execute('BEGIN')
        _validate_ingest_source(db, request, restored=True)
    reconciled = reconcile_approval_receipt(manager, task_id)
    return {**reconciled, 'status':'ALREADY_COMMITTED', 'ingest_result':payload['ingest_result']}


def run_configured_claim_task(cfg, database: Path, task_id: str, request: dict, *, allow_consumed: bool = False) -> dict:
    """Recover a claim, optionally leaving outcome reconciliation to the candidate worker."""
    from .batch_staging import staging_from_config
    policy = cfg.get('sqlite_backup_v1') or {}
    if policy.get('exact_daily_replay') is not True:
        raise StorageError('REGISTRY_CLAIM_EXACT_POLICY_REQUIRED')
    staging = staging_from_config(cfg, Path(database))
    if staging is None:
        raise StorageError('REGISTRY_CLAIM_BACKUP_REQUIRED')
    manager = BackupManager(Path(database), staging.root.parent, keep=policy.get('keep_latest', 1),
                            max_seconds=policy.get('max_copy_seconds', 900),
                            reserve_bytes=policy.get('reserve_bytes', 64 * 1024**2))
    tasks = BatchStagingManager(manager.root / 'registry_tasks')
    if not tasks._directory(task_id).exists():
        return apply_approval_task(manager, task_id, [], actor='service:workflow-v2-queue-claim',
            claim_request=request, max_delta_bytes=policy.get('max_registry_delta_bytes', 128 * 1024**2))
    batch = tasks.read(task_id)
    payload = _json(batch.directory / 'payload.json')
    if (payload.get('actor') != 'service:workflow-v2-queue-claim' or payload.get('revision_ids') != [] or
        payload.get('claim_request') != request or not isinstance(payload.get('claimed'), list)):
        raise StorageError('REGISTRY_CLAIM_RESUME_SCOPE_CHANGED')
    with read_database(manager.source) as db:
        committed = db.execute('SELECT 1 FROM schema_metadata WHERE key=?', (_marker_key(task_id),)).fetchone()
    if committed is None:
        return resume_prepared_ingest_or_claim(manager, task_id, expected_kind='claim')
    with read_database(manager.source) as db:
        db.execute('BEGIN')
        _validate_claim_request(db, tasks, request)
        if not allow_consumed:
            _validate_restored_claim(db, request, payload['claimed'])
    reconciled = reconcile_approval_receipt(manager, task_id)
    return {**reconciled, 'status':'ALREADY_COMMITTED', 'claimed':payload['claimed']}


def run_configured_candidate_task(cfg, database: Path, task_id: str, request: dict, *, engine, attempt) -> dict:
    """Stage one provider candidate using configured runtime knowledge; not wired to production."""
    from .batch_staging import staging_from_config
    from .knowledge_snapshot_evidence import capture_configured_runtime_knowledge
    policy = cfg.get('sqlite_backup_v1') or {}
    if policy.get('exact_daily_replay') is not True:
        raise StorageError('CANDIDATE_EXACT_POLICY_REQUIRED')
    if (not isinstance(request, dict) or not isinstance(request.get('provider'), dict) or
        request['provider'].get('is_external') is not True):
        raise StorageError('CANDIDATE_NON_PROVIDER_PROOF_REQUIRED')
    staging = staging_from_config(cfg, Path(database))
    if staging is None:
        raise StorageError('CANDIDATE_BACKUP_REQUIRED')
    manager = BackupManager(Path(database), staging.root.parent, keep=policy.get('keep_latest', 1),
                            max_seconds=policy.get('max_copy_seconds', 900),
                            reserve_bytes=policy.get('reserve_bytes', 64 * 1024**2))
    tasks = BatchStagingManager(manager.root / 'registry_tasks')
    if tasks._directory(task_id).exists():
        from .registry_covered_task import read_existing_registry_task
        batch = read_existing_registry_task(manager, tasks, task_id)
        payload = _json(batch.directory / 'payload.json')
        original = payload.get('candidate_request')
        keys = ('item', 'worker_id', 'claim_task_id', 'target', 'provider', 'terminology')
        if (payload.get('actor') != 'service:workflow-v2-candidate' or not isinstance(original, dict) or
            any(original.get(key) != request.get(key) for key in keys)):
            raise StorageError('CANDIDATE_RESUME_SCOPE_CHANGED')
        artifacts = {digest:batch.directory / attachment_filename(digest)
                     for digest in payload.get('candidate_artifacts') or []}
        intent_digest = original.get('provider_intent_sha256')
        if intent_digest not in artifacts or _json(artifacts[intent_digest]).get('attempt_id') != getattr(attempt, 'attempt_id', None):
            raise StorageError('CANDIDATE_RESUME_SCOPE_CHANGED')
        with read_database(manager.source) as db:
            db.execute('BEGIN')
            _validate_candidate_task(db, tasks, original, artifacts, restored=True)
            _validate_restored_candidate(db, original, payload.get('candidate_result'))
        receipt = reconcile_approval_receipt(manager, task_id)
        return {**receipt, 'status':'ALREADY_COMMITTED', 'candidate_result':payload['candidate_result']}
    snapshot = capture_configured_runtime_knowledge(cfg, engine,
        max_bytes=policy.get('max_knowledge_snapshot_bytes', 128 * 1024**2))
    provider_meta, provider_files = _collect_provider_bundle(cfg, database, attempt, snapshot['knowledge_sha256'])
    metadata = {key:snapshot[key] for key in ('format','source_directory','files','knowledge_sha256')}
    bound = {**request, 'knowledge':snapshot['knowledge'], 'knowledge_snapshot':metadata,
             'policy_version':snapshot['policy_version'], **provider_meta}
    return apply_approval_task(manager, task_id, [], actor='service:workflow-v2-candidate', candidate_request=bound,
        task_artifacts={**provider_files, **snapshot['attachments']},
        max_delta_bytes=policy.get('max_registry_delta_bytes', 128 * 1024**2))


def candidate_task_id(claim_task_id: str, queue_id: str) -> str:
    if not isinstance(claim_task_id, str) or not claim_task_id or not isinstance(queue_id, str) or not queue_id:
        raise StorageError('CANDIDATE_IDENTITY_INVALID')
    raw = json.dumps([claim_task_id, queue_id], ensure_ascii=False, separators=(',', ':')).encode('utf8')
    return 'workflow-candidate-' + hashlib.sha256(raw).hexdigest()


def candidate_batch_task_id(claim_task_id: str) -> str:
    if not isinstance(claim_task_id, str) or not claim_task_id:
        raise StorageError('CANDIDATE_BATCH_IDENTITY_INVALID')
    return 'workflow-candidate-batch-' + hashlib.sha256(claim_task_id.encode('utf8')).hexdigest()


def run_configured_candidate_batch_task(cfg, database: Path, *, claim_task_id: str,
                                        candidates: list[dict], engine) -> dict:
    """Stage several proven provider candidates with one recovery baseline.

    Experimental: provider responses and transaction-bound local resolutions
    must each carry their own evidence; production wiring remains separate.
    """
    from .batch_staging import staging_from_config
    from .knowledge_snapshot_evidence import capture_configured_runtime_knowledge
    policy = cfg.get('sqlite_backup_v1') or {}
    if (policy.get('exact_daily_replay') is not True or not isinstance(candidates, list) or
        not 1 <= len(candidates) <= 500):
        raise StorageError('CANDIDATE_BATCH_CONTEXT_INVALID')
    staging = staging_from_config(cfg, Path(database))
    if staging is None:
        raise StorageError('CANDIDATE_BACKUP_REQUIRED')
    manager = BackupManager(Path(database), staging.root.parent, keep=policy.get('keep_latest', 1),
                            max_seconds=policy.get('max_copy_seconds', 900),
                            reserve_bytes=policy.get('reserve_bytes', 64 * 1024**2))
    task_id = candidate_batch_task_id(claim_task_id)
    tasks = BatchStagingManager(manager.root / 'registry_tasks')
    if tasks._directory(task_id).exists():
        from .registry_covered_task import read_existing_registry_task
        batch = read_existing_registry_task(manager, tasks, task_id)
        payload = _json(batch.directory / 'payload.json')
        saved = (payload.get('candidate_batch_request') or {}).get('candidates') or []
        keys = ('item','worker_id','claim_task_id','target','terminology','provider','local_resolution_proof')
        if (len(saved) != len(candidates) or any(not isinstance(entry, dict) or not isinstance(entry.get('request'), dict)
            or any(old.get(key) != entry['request'].get(key) for key in keys) for old, entry in zip(saved, candidates))):
            raise StorageError('CANDIDATE_BATCH_RESUME_SCOPE_CHANGED')
        return reconcile_configured_candidate_batch(cfg, database, claim_task_id=claim_task_id)
    snapshot = capture_configured_runtime_knowledge(cfg, engine,
        max_bytes=policy.get('max_knowledge_snapshot_bytes', 128 * 1024**2))
    artifacts, bound = dict(snapshot['attachments']), []
    for entry in candidates:
        if (not isinstance(entry, dict) or not isinstance(entry.get('request'), dict) or
            entry['request'].get('claim_task_id') != claim_task_id):
            raise StorageError('CANDIDATE_BATCH_SOURCE_PROOF_REQUIRED')
        external = (entry['request'].get('provider') or {}).get('is_external')
        if external is True and entry.get('attempt') is not None:
            metadata, provider_files = _collect_provider_bundle(cfg, database, entry['attempt'], snapshot['knowledge_sha256'])
            artifacts.update(provider_files)
            bound.append({**entry['request'], **metadata})
        elif external is False and entry['request'].get('local_resolution_proof') == 'SQLITE_SNAPSHOT_RESOLVER_V1':
            bound.append(dict(entry['request']))
        else:
            raise StorageError('CANDIDATE_BATCH_SOURCE_PROOF_REQUIRED')
    metadata = {key:snapshot[key] for key in ('format','source_directory','files','knowledge_sha256')}
    batch = {'knowledge':snapshot['knowledge'], 'knowledge_snapshot':metadata,
             'policy_version':snapshot['policy_version'], 'candidates':bound}
    return apply_approval_task(manager, task_id, [], actor='service:workflow-v2-candidate-batch',
        candidate_batch_request=batch, task_artifacts=artifacts,
        max_delta_bytes=policy.get('max_registry_delta_bytes', 128 * 1024**2))


def reconcile_configured_candidate_batch(cfg, database: Path, *, claim_task_id: str) -> dict:
    """Reconcile an exact batch before invoking any provider again."""
    from .batch_staging import staging_from_config
    policy = cfg.get('sqlite_backup_v1') or {}
    if policy.get('exact_daily_replay') is not True:
        raise StorageError('CANDIDATE_EXACT_POLICY_REQUIRED')
    staging = staging_from_config(cfg, Path(database))
    if staging is None:
        raise StorageError('CANDIDATE_BACKUP_REQUIRED')
    manager = BackupManager(Path(database), staging.root.parent, keep=policy.get('keep_latest', 1),
                            max_seconds=policy.get('max_copy_seconds', 900),
                            reserve_bytes=policy.get('reserve_bytes', 64 * 1024**2))
    task_id = candidate_batch_task_id(claim_task_id)
    tasks = BatchStagingManager(manager.root / 'registry_tasks')
    if not tasks._directory(task_id).exists():
        return {'status':'NOT_FOUND', 'task_id':task_id}
    from .registry_covered_task import read_existing_registry_task
    batch = read_existing_registry_task(manager, tasks, task_id)
    payload = _json(batch.directory / 'payload.json')
    requests = _expand_candidate_batch(payload.get('candidate_batch_request'))
    results = payload.get('candidate_batch_results')
    queue_ids = [str((request.get('item') or {}).get('queue_id') or '') for request in requests]
    if (payload.get('actor') != 'service:workflow-v2-candidate-batch' or
        any(request['claim_task_id'] != claim_task_id for request in requests) or
        not all(queue_ids) or len(queue_ids) != len(set(queue_ids)) or
        not isinstance(results, list) or len(results) != len(requests)):
        raise StorageError('CANDIDATE_BATCH_RESUME_SCOPE_CHANGED')
    with read_database(manager.source) as db:
        marker = db.execute('SELECT value FROM schema_metadata WHERE key=?', (_marker_key(task_id),)).fetchone()
    if marker is None:
        resumed = resume_prepared_candidate_batch(manager, task_id)
        if resumed['status'] == 'COMMITTED_RECEIPT_PENDING':
            raise StorageError('CANDIDATE_BATCH_RECEIPT_PENDING')
        return {**resumed, 'status':'ALREADY_COMMITTED', 'queue_ids':queue_ids}
    artifacts = {digest:batch.directory / attachment_filename(digest) for digest in payload.get('candidate_artifacts') or []}
    with read_database(manager.source) as db:
        db.execute('BEGIN')
        cache = {}
        for request, result in zip(requests, results):
            _validate_candidate_task(db, tasks, request, artifacts, restored=True, knowledge_cache=cache)
            _validate_restored_candidate(db, request, result)
    receipt = reconcile_approval_receipt(manager, task_id)
    return {**receipt, 'status':'ALREADY_COMMITTED', 'candidate_batch_results':results, 'queue_ids':queue_ids}


def outcome_task_id(claim_task_id: str, queue_id: str) -> str:
    if not isinstance(claim_task_id, str) or not claim_task_id or not isinstance(queue_id, str) or not queue_id:
        raise StorageError('QUEUE_OUTCOME_IDENTITY_INVALID')
    raw = json.dumps([claim_task_id, queue_id], ensure_ascii=False, separators=(',', ':')).encode('utf8')
    return 'workflow-outcome-' + hashlib.sha256(raw).hexdigest()


def run_configured_outcome_task(cfg, database: Path, request: dict, *, artifacts: dict | None = None) -> dict:
    """Stage a queue outcome; semantic evidence validation is still experimental."""
    from .batch_staging import staging_from_config
    policy = cfg.get('sqlite_backup_v1') or {}
    if policy.get('exact_daily_replay') is not True or not isinstance(request, dict) or not isinstance(request.get('item'), dict):
        raise StorageError('QUEUE_OUTCOME_EXACT_POLICY_REQUIRED')
    staging = staging_from_config(cfg, Path(database))
    if staging is None:
        raise StorageError('QUEUE_OUTCOME_BACKUP_REQUIRED')
    manager = BackupManager(Path(database), staging.root.parent, keep=policy.get('keep_latest', 1),
                            max_seconds=policy.get('max_copy_seconds', 900),
                            reserve_bytes=policy.get('reserve_bytes', 64 * 1024**2))
    task_id = outcome_task_id(request.get('claim_task_id'), request['item'].get('queue_id'))
    tasks = BatchStagingManager(manager.root / 'registry_tasks')
    if not tasks._directory(task_id).exists():
        return apply_approval_task(manager, task_id, [], actor='service:workflow-v2-outcome',
            outcome_request=request, task_artifacts=artifacts or {},
            max_delta_bytes=policy.get('max_registry_delta_bytes', 128 * 1024**2))
    from .registry_covered_task import read_existing_registry_task
    batch = read_existing_registry_task(manager, tasks, task_id)
    payload = _json(batch.directory / 'payload.json')
    if payload.get('actor') != 'service:workflow-v2-outcome' or payload.get('outcome_request') != request:
        raise StorageError('QUEUE_OUTCOME_RESUME_SCOPE_CHANGED')
    with read_database(manager.source) as db:
        db.execute('BEGIN')
        _validate_outcome_claim(db, tasks, request, restored=True)
        _validate_restored_outcome(db, request, payload.get('outcome_result'))
        _validate_restored_outcome_provider(db, tasks, payload, batch)
        outcome_artifacts = {digest:batch.directory / attachment_filename(digest)
                             for digest in payload.get('outcome_artifacts') or []}
        if _validate_outcome_evidence(db, tasks, request, outcome_artifacts, restored=True) != (payload.get('outcome_result') or {}).get('qa_evidence'):
            raise StorageError('QUEUE_OUTCOME_QA_RESTORED_MISMATCH')
    receipt = reconcile_approval_receipt(manager, task_id)
    return {**receipt, 'status':'ALREADY_COMMITTED', 'outcome_result':payload['outcome_result']}


def run_configured_no_resolution(cfg, database: Path, request: dict, *, engine, attempt, resolution_source='missing') -> dict:
    """Stage an empty provider response only with replayable source evidence."""
    from .knowledge_snapshot_evidence import capture_configured_runtime_knowledge
    policy = cfg.get('sqlite_backup_v1') or {}
    if policy.get('exact_daily_replay') is not True or request.get('cause') != 'NO_RESOLUTION':
        raise StorageError('QUEUE_OUTCOME_EXACT_POLICY_REQUIRED')
    prior = reconcile_configured_outcome(cfg, database, claim_task_id=request['claim_task_id'], item=request['item'])
    if prior['status'] == 'ALREADY_COMMITTED':
        saved = prior.get('outcome_request') or {}
        if any(saved.get(key) != request.get(key) for key in ('cause','action','retry','error','claim_task_id','worker_id','item')):
            raise StorageError('QUEUE_OUTCOME_RESUME_SCOPE_CHANGED')
        return prior
    snapshot = capture_configured_runtime_knowledge(cfg, engine,
        max_bytes=policy.get('max_knowledge_snapshot_bytes', 128 * 1024**2))
    if resolution_source == 'terminology_conflict':
        provider_meta, provider_files = {'mode':'TERMINOLOGY_CONFLICT'}, {}
    elif resolution_source == 'missing':
        provider_meta, provider_files = _collect_provider_bundle(cfg, database, attempt, snapshot['knowledge_sha256'])
        provider_meta['mode'] = 'PROVIDER_EMPTY'
    else:
        raise StorageError('NO_RESOLUTION_SOURCE_UNSUPPORTED')
    metadata = {key:snapshot[key] for key in ('format','source_directory','files','knowledge_sha256')}
    proof = {'knowledge':snapshot['knowledge'], 'knowledge_snapshot':metadata,
             'policy_version':snapshot['policy_version'], **provider_meta}
    return run_configured_outcome_task(cfg, database, {**request, 'resolution_proof':proof},
                                      artifacts={**provider_files, **snapshot['attachments']})


def run_configured_qa_outcome(cfg, database: Path, request: dict, *, engine, attempt) -> dict:
    """Bind a QA rejection to configured knowledge and a completed provider attempt."""
    from .knowledge_snapshot_evidence import capture_configured_runtime_knowledge
    policy = cfg.get('sqlite_backup_v1') or {}
    if policy.get('exact_daily_replay') is not True or not isinstance(request, dict) or request.get('cause') != 'QA_REJECTION':
        raise StorageError('QUEUE_OUTCOME_EXACT_POLICY_REQUIRED')
    candidate = request.get('candidate_request')
    if not isinstance(candidate, dict) or (candidate.get('provider') or {}).get('is_external') is not True:
        raise StorageError('QUEUE_OUTCOME_QA_SOURCE_PROOF_REQUIRED')
    # A committed outcome is recovered from its own immutable bundle; no
    # provider or live dictionary read is required after the queue changed.
    prior = reconcile_configured_outcome(cfg, database, claim_task_id=request['claim_task_id'], item=request['item'])
    if prior['status'] == 'ALREADY_COMMITTED':
        saved = prior.get('outcome_request') or {}
        if (any(saved.get(key) != request.get(key) for key in ('cause','action','retry','error','claim_task_id','worker_id','item')) or
            any((saved.get('candidate_request') or {}).get(key) != candidate.get(key)
                for key in ('item','claim_task_id','worker_id','target','terminology','provider'))):
            raise StorageError('QUEUE_OUTCOME_RESUME_SCOPE_CHANGED')
        return prior
    snapshot = capture_configured_runtime_knowledge(cfg, engine,
        max_bytes=policy.get('max_knowledge_snapshot_bytes', 128 * 1024**2))
    provider_meta, provider_files = _collect_provider_bundle(cfg, database, attempt, snapshot['knowledge_sha256'])
    metadata = {key:snapshot[key] for key in ('format','source_directory','files','knowledge_sha256')}
    candidate = {**candidate, 'knowledge':snapshot['knowledge'], 'knowledge_snapshot':metadata,
                 'policy_version':snapshot['policy_version'], **provider_meta}
    return run_configured_outcome_task(cfg, database, {**request, 'candidate_request':candidate},
                                      artifacts={**provider_files, **snapshot['attachments']})


def reconcile_configured_outcome(cfg, database: Path, *, claim_task_id: str, item: dict) -> dict:
    """Recover a committed queue outcome without invoking the provider again."""
    from .batch_staging import staging_from_config
    policy = cfg.get('sqlite_backup_v1') or {}
    if policy.get('exact_daily_replay') is not True or not isinstance(item, dict):
        raise StorageError('QUEUE_OUTCOME_EXACT_POLICY_REQUIRED')
    staging = staging_from_config(cfg, Path(database))
    if staging is None:
        raise StorageError('QUEUE_OUTCOME_BACKUP_REQUIRED')
    task_id = outcome_task_id(claim_task_id, item.get('queue_id'))
    manager = BackupManager(Path(database), staging.root.parent, keep=policy.get('keep_latest', 1),
                            max_seconds=policy.get('max_copy_seconds', 900),
                            reserve_bytes=policy.get('reserve_bytes', 64 * 1024**2))
    tasks = BatchStagingManager(manager.root / 'registry_tasks')
    if not tasks._directory(task_id).exists():
        return {'status':'NOT_FOUND', 'task_id':task_id}
    from .registry_covered_task import read_existing_registry_task
    batch = read_existing_registry_task(manager, tasks, task_id)
    payload = _json(batch.directory / 'payload.json')
    request = payload.get('outcome_request')
    if (payload.get('actor') != 'service:workflow-v2-outcome' or not isinstance(request, dict) or
        request.get('claim_task_id') != claim_task_id or request.get('item') != item):
        raise StorageError('QUEUE_OUTCOME_RESUME_SCOPE_CHANGED')
    with read_database(manager.source) as db:
        marker = db.execute('SELECT value FROM schema_metadata WHERE key=?', (_marker_key(task_id),)).fetchone()
    if marker is None:
        resumed = resume_prepared_outcome(manager, task_id)
        if resumed['status'] == 'COMMITTED_RECEIPT_PENDING':
            raise StorageError('QUEUE_OUTCOME_RECEIPT_PENDING')
        return {**resumed, 'status':'ALREADY_COMMITTED', 'outcome_request':request}
    with read_database(manager.source) as db:
        db.execute('BEGIN')
        _validate_outcome_claim(db, tasks, request, restored=True)
        _validate_restored_outcome(db, request, payload.get('outcome_result'))
        _validate_restored_outcome_provider(db, tasks, payload, batch)
        outcome_artifacts = {digest:batch.directory / attachment_filename(digest)
                             for digest in payload.get('outcome_artifacts') or []}
        if _validate_outcome_evidence(db, tasks, request, outcome_artifacts, restored=True) != (payload.get('outcome_result') or {}).get('qa_evidence'):
            raise StorageError('QUEUE_OUTCOME_QA_RESTORED_MISMATCH')
    receipt = reconcile_approval_receipt(manager, task_id)
    return {**receipt, 'status':'ALREADY_COMMITTED', 'outcome_result':payload['outcome_result'],
            'outcome_request':request}


def reconcile_configured_candidate(cfg, database: Path, *, claim_task_id: str, item: dict) -> dict:
    """Prove a committed candidate before a worker considers another provider call."""
    from .batch_staging import staging_from_config
    policy = cfg.get('sqlite_backup_v1') or {}
    if policy.get('exact_daily_replay') is not True or not isinstance(item, dict):
        raise StorageError('CANDIDATE_EXACT_POLICY_REQUIRED')
    staging = staging_from_config(cfg, Path(database))
    if staging is None:
        raise StorageError('CANDIDATE_BACKUP_REQUIRED')
    task_id = candidate_task_id(claim_task_id, item.get('queue_id'))
    manager = BackupManager(Path(database), staging.root.parent, keep=policy.get('keep_latest', 1),
                            max_seconds=policy.get('max_copy_seconds', 900),
                            reserve_bytes=policy.get('reserve_bytes', 64 * 1024**2))
    tasks = BatchStagingManager(manager.root / 'registry_tasks')
    if not tasks._directory(task_id).exists():
        return {'status':'NOT_FOUND', 'task_id':task_id}
    from .registry_covered_task import read_existing_registry_task
    batch = read_existing_registry_task(manager, tasks, task_id)
    payload = _json(batch.directory / 'payload.json')
    request = payload.get('candidate_request')
    if (payload.get('actor') != 'service:workflow-v2-candidate' or not isinstance(request, dict) or
        request.get('claim_task_id') != claim_task_id or request.get('item') != item):
        raise StorageError('CANDIDATE_RESUME_SCOPE_CHANGED')
    with read_database(manager.source) as db:
        marker = db.execute('SELECT value FROM schema_metadata WHERE key=?', (_marker_key(task_id),)).fetchone()
    if marker is None:
        resumed = resume_prepared_candidate(manager, task_id)
        if resumed['status'] == 'COMMITTED_RECEIPT_PENDING':
            raise StorageError('CANDIDATE_RECEIPT_PENDING')
        return {**resumed, 'status':'ALREADY_COMMITTED'}
    artifacts = {digest:batch.directory / attachment_filename(digest) for digest in payload.get('candidate_artifacts') or []}
    with read_database(manager.source) as db:
        db.execute('BEGIN')
        _validate_candidate_task(db, tasks, request, artifacts, restored=True)
        _validate_restored_candidate(db, request, payload.get('candidate_result'))
    receipt = reconcile_approval_receipt(manager, task_id)
    return {**receipt, 'status':'ALREADY_COMMITTED', 'candidate_result':payload['candidate_result']}


def resume_prepared_owner(manager: BackupManager, task_id: str, revision_ids: list[str], *, actor: str,
                          owner_edits: dict, expected_target_hashes: dict, task_evidence: dict,
                          task_artifacts: dict) -> dict:
    """Resume an exact staged manual review with immutable source evidence."""
    from .owner_approval_evidence import validate_owner_approval
    from .registry_state_fingerprint import registry_state_fingerprint
    staging = BatchStagingManager(manager.root / 'registry_tasks')
    with _exclusive_lock(manager.root / 'locks' / 'backup.lock'):
        batch = staging.read(task_id)
        payload = _json(batch.directory / 'payload.json')
        evidence = _json(batch.directory / 'qa_evidence.json')
        descriptor, prestate, prior = payload.get('delta') or {}, payload.get('prepared_prestate'), payload.get('prepared_prior_sequence')
        if (batch.source_type != 'REGISTRY_APPROVAL_TASK' or payload.get('actor') != actor or
            payload.get('revision_ids') != revision_ids or payload.get('owner_edits') != owner_edits or
            payload.get('expected_target_hashes') != expected_target_hashes or payload.get('task_evidence') != task_evidence or
            payload.get('candidate_artifacts') != sorted(task_artifacts) or payload.get('delegated_grant') is not None or
            payload.get('policy_decisions') is not None or not isinstance(prestate, dict) or type(prior) is not int or prior < 0):
            raise StorageError('OWNER_PREPARED_SCOPE_CHANGED')
        for digest, path in task_artifacts.items():
            if sha256_file(Path(path)) != digest:
                raise StorageError('OWNER_PREPARED_INPUT_CHANGED')
        receipt_path = batch.directory / 'registry_committed.json'
        if receipt_path.is_symlink() or receipt_path.resolve() != receipt_path:
            raise StorageError('OWNER_PREPARED_RECEIPT_UNSAFE')
        with read_database(manager.source) as db:
            db.execute('BEGIN')
            row = db.execute('SELECT value FROM schema_metadata WHERE key=?', (_marker_key(task_id),)).fetchone()
            if row is not None:
                marker = json.loads(row[0])
                identity = database_identity(db)
                if (marker.get('format') != 'ACTION_REGISTRY_APPROVAL_COMMIT_V1' or
                    marker.get('task_id') != task_id or marker.get('database_id') != identity['metadata'].get('database_id') or
                    marker.get('base_commit_id') != batch.base_commit_id or marker.get('payload_hash') != batch.payload_hash or
                    marker.get('evidence_hash') != batch.evidence_hash or marker.get('sequence') != prior + 1):
                    raise StorageError('OWNER_PREPARED_MARKER_MISMATCH')
                approved = validate_owner_approval(db, payload, evidence, restored=True)
                if receipt_path.exists():
                    if _json(receipt_path) != marker:
                        raise StorageError('REGISTRY_APPROVAL_RECEIPT_MISMATCH')
                else:
                    try:
                        _publish_json(receipt_path, marker)
                    except OSError:
                        return {'status':'COMMITTED_RECEIPT_PENDING', 'approved_revision_ids':approved, **marker}
                return {'status':'ALREADY_COMMITTED', 'approved_revision_ids':approved, **marker}
        if receipt_path.exists():
            raise StorageError('OWNER_PREPARED_ALREADY_HAS_RECEIPT')
        backup_id = descriptor.get('base_backup_id')
        if backup_id not in manager._current():
            raise StorageError('OWNER_PREPARED_BACKUP_UNAVAILABLE')
        backup = manager.verify(backup_id)
        if backup.get('file_sha256') != descriptor.get('base_backup_sha256'):
            raise StorageError('OWNER_PREPARED_BACKUP_CHANGED')
        delta_path = batch.directory / attachment_filename(descriptor.get('sha256'))
        with connect(manager.source) as db:
            db.execute('BEGIN IMMEDIATE')
            identity = database_identity(db)
            seq_row = db.execute("SELECT value FROM schema_metadata WHERE key='registry_approval_sequence'").fetchone()
            try:
                current = int(seq_row[0]) if seq_row else 0
            except (ValueError, TypeError) as exc:
                raise StorageError('OWNER_PREPARED_SEQUENCE_INVALID') from exc
            if (identity['commit_id'] != batch.base_commit_id or
                identity['metadata'].get('database_id') != backup['database_id'] or current != prior or
                db.execute('SELECT 1 FROM schema_metadata WHERE key=?', (_marker_key(task_id),)).fetchone() or
                registry_state_fingerprint(db) != prestate):
                raise StorageError('OWNER_PREPARED_BASELINE_CHANGED')
            validate_owner_approval(db, payload, evidence, restored=False)
            apply_registry_delta(db, delta_path, expected_sha256=descriptor['sha256'], intermediate_fingerprint=prestate)
            approved = validate_owner_approval(db, payload, evidence, restored=True)
            marker = {'format':'ACTION_REGISTRY_APPROVAL_COMMIT_V1', 'task_id':task_id,
                      'database_id':backup['database_id'], 'base_commit_id':identity['commit_id'],
                      'payload_hash':batch.payload_hash, 'evidence_hash':batch.evidence_hash, 'sequence':prior + 1}
            db.execute('INSERT INTO schema_metadata(key,value) VALUES(?,?)', (_marker_key(task_id), json.dumps(marker, sort_keys=True)))
            db.execute("INSERT INTO schema_metadata(key,value) VALUES('registry_approval_sequence',?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(prior + 1),))
            db.commit()
        try:
            _publish_json(receipt_path, marker)
            status = 'COMMITTED'
        except OSError:
            status = 'COMMITTED_RECEIPT_PENDING'
    return {'status':status, 'approved_revision_ids':approved, **marker}


def resume_prepared_delegated(manager: BackupManager, task_id: str) -> dict:
    """Resume a delegated approval only with the exact staged authorization."""
    from ..localization.delegated_approval import validate_delegation, validate_delegated_revision
    from .registry_state_fingerprint import registry_state_fingerprint
    staging = BatchStagingManager(manager.root / 'registry_tasks')
    with _exclusive_lock(manager.root / 'locks' / 'backup.lock'):
        batch = staging.read(task_id)
        payload = _json(batch.directory / 'payload.json')
        grant, actor, revisions = payload.get('delegated_grant'), payload.get('actor'), payload.get('revision_ids')
        descriptor, prestate, prior = payload.get('delta') or {}, payload.get('prepared_prestate'), payload.get('prepared_prior_sequence')
        refresh = payload.get('refresh_delegated_freshness')
        if (batch.source_type != 'REGISTRY_APPROVAL_TASK' or not isinstance(grant, dict) or
            not isinstance(revisions, list) or not revisions or len(revisions) != len(set(revisions)) or
            any(not isinstance(value, str) or not value for value in revisions) or
            type(refresh) is not bool or payload.get('owner_edits') or payload.get('policy_decisions') is not None or
            not isinstance(prestate, dict) or type(prior) is not int or prior < 0):
            raise StorageError('REGISTRY_DELEGATED_PREPARED_EVIDENCE_INVALID')
        validate_delegation(grant, actor)
        try:
            copies = {grant['reviews'][revision]['evidence_sha256']:
                batch.directory / attachment_filename(grant['reviews'][revision]['evidence_sha256']) for revision in revisions}
        except (KeyError, TypeError) as exc:
            raise StorageError('REGISTRY_DELEGATED_PREPARED_EVIDENCE_INVALID') from exc
        receipt_path = batch.directory / 'registry_committed.json'
        if receipt_path.is_symlink() or receipt_path.resolve() != receipt_path:
            raise StorageError('REGISTRY_DELEGATED_PREPARED_RECEIPT_UNSAFE')
        with read_database(manager.source) as db:
            db.execute('BEGIN')
            row = db.execute('SELECT value FROM schema_metadata WHERE key=?', (_marker_key(task_id),)).fetchone()
            if row is not None:
                marker = json.loads(row[0])
                identity = database_identity(db)
                if (marker.get('format') != 'ACTION_REGISTRY_APPROVAL_COMMIT_V1' or
                    marker.get('task_id') != task_id or marker.get('database_id') != identity['metadata'].get('database_id') or
                    marker.get('base_commit_id') != batch.base_commit_id or marker.get('payload_hash') != batch.payload_hash or
                    marker.get('evidence_hash') != batch.evidence_hash or marker.get('sequence') != prior + 1):
                    raise StorageError('REGISTRY_DELEGATED_PREPARED_MARKER_MISMATCH')
                for revision in revisions:
                    validate_delegated_revision(db, grant, actor=actor, revision_id=revision, evidence_copies=copies)
                if receipt_path.exists():
                    if _json(receipt_path) != marker:
                        raise StorageError('REGISTRY_APPROVAL_RECEIPT_MISMATCH')
                else:
                    try:
                        _publish_json(receipt_path, marker)
                    except OSError:
                        return {'status':'COMMITTED_RECEIPT_PENDING', **marker}
                return {'status':'ALREADY_COMMITTED', **marker}
        if receipt_path.exists():
            raise StorageError('REGISTRY_DELEGATED_PREPARED_ALREADY_HAS_RECEIPT')
        backup_id = descriptor.get('base_backup_id')
        if backup_id not in manager._current():
            raise StorageError('REGISTRY_DELEGATED_PREPARED_BACKUP_UNAVAILABLE')
        backup = manager.verify(backup_id)
        if backup.get('file_sha256') != descriptor.get('base_backup_sha256'):
            raise StorageError('REGISTRY_DELEGATED_PREPARED_BACKUP_CHANGED')
        delta_path = batch.directory / attachment_filename(descriptor.get('sha256'))
        with connect(manager.source) as db:
            db.execute('BEGIN IMMEDIATE')
            identity = database_identity(db)
            seq_row = db.execute("SELECT value FROM schema_metadata WHERE key='registry_approval_sequence'").fetchone()
            try:
                current = int(seq_row[0]) if seq_row else 0
            except (ValueError, TypeError) as exc:
                raise StorageError('REGISTRY_DELEGATED_PREPARED_SEQUENCE_INVALID') from exc
            if (identity['commit_id'] != batch.base_commit_id or
                identity['metadata'].get('database_id') != backup['database_id'] or current != prior or
                db.execute('SELECT 1 FROM schema_metadata WHERE key=?', (_marker_key(task_id),)).fetchone() or
                registry_state_fingerprint(db) != prestate):
                raise StorageError('REGISTRY_DELEGATED_PREPARED_BASELINE_CHANGED')
            for revision in revisions:
                validate_delegated_revision(db, grant, actor=actor, revision_id=revision, require_approved=False,
                                            allow_stale_unit=refresh, evidence_copies=copies)
            apply_registry_delta(db, delta_path, expected_sha256=descriptor['sha256'], intermediate_fingerprint=prestate)
            for revision in revisions:
                validate_delegated_revision(db, grant, actor=actor, revision_id=revision, evidence_copies=copies)
            marker = {'format':'ACTION_REGISTRY_APPROVAL_COMMIT_V1', 'task_id':task_id,
                      'database_id':backup['database_id'], 'base_commit_id':identity['commit_id'],
                      'payload_hash':batch.payload_hash, 'evidence_hash':batch.evidence_hash, 'sequence':prior + 1}
            db.execute('INSERT INTO schema_metadata(key,value) VALUES(?,?)', (_marker_key(task_id), json.dumps(marker, sort_keys=True)))
            db.execute("INSERT INTO schema_metadata(key,value) VALUES('registry_approval_sequence',?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(prior + 1),))
            db.commit()
        try:
            _publish_json(receipt_path, marker)
            status = 'COMMITTED'
        except OSError:
            status = 'COMMITTED_RECEIPT_PENDING'
    return {'status':status, 'approved_revision_ids':{revision:revision for revision in revisions}, **marker}


def resume_prepared_policy(manager: BackupManager, task_id: str) -> dict:
    """Resume a staged auto-policy task with unchanged baseline and gates."""
    from .registry_policy_gate import validate_policy_decision, verify_restored_policy_result
    from .registry_state_fingerprint import registry_state_fingerprint
    staging = BatchStagingManager(manager.root / 'registry_tasks')
    with _exclusive_lock(manager.root / 'locks' / 'backup.lock'):
        batch = staging.read(task_id)
        payload = _json(batch.directory / 'payload.json')
        decisions, context = payload.get('policy_decisions'), payload.get('policy_context')
        descriptor, prestate, prior = payload.get('delta') or {}, payload.get('prepared_prestate'), payload.get('prepared_prior_sequence')
        if (batch.source_type != 'REGISTRY_APPROVAL_TASK' or payload.get('actor') != 'human:workflow-v2-auto-policy' or
            not isinstance(decisions, list) or not decisions or not isinstance(context, dict) or
            any(not isinstance(item, dict) for item in decisions) or
            payload.get('revision_ids') != [item.get('revision_id') for item in decisions] or
            payload.get('delegated_grant') is not None or payload.get('owner_edits') or
            not isinstance(prestate, dict) or type(prior) is not int or prior < 0):
            raise StorageError('REGISTRY_POLICY_PREPARED_EVIDENCE_INVALID')
        receipt_path = batch.directory / 'registry_committed.json'
        if receipt_path.is_symlink() or receipt_path.resolve() != receipt_path:
            raise StorageError('REGISTRY_POLICY_PREPARED_RECEIPT_UNSAFE')
        with read_database(manager.source) as db:
            db.execute('BEGIN')
            row = db.execute('SELECT value FROM schema_metadata WHERE key=?', (_marker_key(task_id),)).fetchone()
            if row is not None:
                marker = json.loads(row[0])
                identity = database_identity(db)
                if (marker.get('format') != 'ACTION_REGISTRY_APPROVAL_COMMIT_V1' or
                    marker.get('task_id') != task_id or marker.get('database_id') != identity['metadata'].get('database_id') or
                    marker.get('base_commit_id') != batch.base_commit_id or marker.get('payload_hash') != batch.payload_hash or
                    marker.get('evidence_hash') != batch.evidence_hash or marker.get('sequence') != prior + 1):
                    raise StorageError('REGISTRY_POLICY_PREPARED_MARKER_MISMATCH')
                for decision in decisions:
                    verify_restored_policy_result(db, decision, context)
                if receipt_path.exists():
                    if _json(receipt_path) != marker:
                        raise StorageError('REGISTRY_APPROVAL_RECEIPT_MISMATCH')
                else:
                    try:
                        _publish_json(receipt_path, marker)
                    except OSError:
                        return {'status':'COMMITTED_RECEIPT_PENDING', 'policy_decisions':decisions, **marker}
                return {'status':'ALREADY_COMMITTED', 'policy_decisions':decisions, **marker}
        if receipt_path.exists():
            raise StorageError('REGISTRY_POLICY_PREPARED_ALREADY_HAS_RECEIPT')
        backup_id = descriptor.get('base_backup_id')
        if backup_id not in manager._current():
            raise StorageError('REGISTRY_POLICY_PREPARED_BACKUP_UNAVAILABLE')
        backup = manager.verify(backup_id)
        if backup.get('file_sha256') != descriptor.get('base_backup_sha256'):
            raise StorageError('REGISTRY_POLICY_PREPARED_BACKUP_CHANGED')
        delta_path = batch.directory / attachment_filename(descriptor.get('sha256'))
        with connect(manager.source) as db:
            db.execute('BEGIN IMMEDIATE')
            identity = database_identity(db)
            seq_row = db.execute("SELECT value FROM schema_metadata WHERE key='registry_approval_sequence'").fetchone()
            try:
                current = int(seq_row[0]) if seq_row else 0
            except (ValueError, TypeError) as exc:
                raise StorageError('REGISTRY_POLICY_PREPARED_SEQUENCE_INVALID') from exc
            if (identity['commit_id'] != batch.base_commit_id or
                identity['metadata'].get('database_id') != backup['database_id'] or current != prior or
                db.execute('SELECT 1 FROM schema_metadata WHERE key=?', (_marker_key(task_id),)).fetchone() or
                registry_state_fingerprint(db) != prestate):
                raise StorageError('REGISTRY_POLICY_PREPARED_BASELINE_CHANGED')
            for decision in decisions:
                validate_policy_decision(db, decision, context)
            apply_registry_delta(db, delta_path, expected_sha256=descriptor['sha256'], intermediate_fingerprint=prestate)
            for decision in decisions:
                verify_restored_policy_result(db, decision, context)
            marker = {'format':'ACTION_REGISTRY_APPROVAL_COMMIT_V1', 'task_id':task_id,
                      'database_id':backup['database_id'], 'base_commit_id':identity['commit_id'],
                      'payload_hash':batch.payload_hash, 'evidence_hash':batch.evidence_hash, 'sequence':prior + 1}
            db.execute('INSERT INTO schema_metadata(key,value) VALUES(?,?)', (_marker_key(task_id), json.dumps(marker, sort_keys=True)))
            db.execute("INSERT INTO schema_metadata(key,value) VALUES('registry_approval_sequence',?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(prior + 1),))
            db.commit()
        try:
            _publish_json(receipt_path, marker)
            status = 'COMMITTED'
        except OSError:
            status = 'COMMITTED_RECEIPT_PENDING'
    return {'status':status, 'policy_decisions':decisions, **marker}


def resume_prepared_ingest_or_claim(manager: BackupManager, task_id: str, *, expected_kind: str) -> dict:
    """Resume a staged source or queue claim only on its exact original baseline."""
    from .registry_state_fingerprint import registry_state_fingerprint
    if expected_kind not in {'ingest', 'claim'}:
        raise StorageError('REGISTRY_PREPARED_KIND_INVALID')
    staging = BatchStagingManager(manager.root / 'registry_tasks')
    with _exclusive_lock(manager.root / 'locks' / 'backup.lock'):
        batch = staging.read(task_id)
        payload = _json(batch.directory / 'payload.json')
        request = payload.get(expected_kind + '_request')
        result_key = 'ingest_result' if expected_kind == 'ingest' else 'claimed'
        result = payload.get(result_key)
        descriptor, prestate, prior = payload.get('delta') or {}, payload.get('prepared_prestate'), payload.get('prepared_prior_sequence')
        expected_actor = 'service:workflow-v2-source-ingest' if expected_kind == 'ingest' else 'service:workflow-v2-queue-claim'
        if (batch.source_type != 'REGISTRY_APPROVAL_TASK' or payload.get('actor') != expected_actor or
            payload.get('revision_ids') != [] or not isinstance(request, dict) or
            not isinstance(result, dict if expected_kind == 'ingest' else list) or
            not isinstance(prestate, dict) or type(prior) is not int or prior < 0 or
            (expected_kind == 'ingest' and not request.get('fact_commit_id'))):
            raise StorageError('REGISTRY_PREPARED_EVIDENCE_INVALID')
        receipt_path = batch.directory / 'registry_committed.json'
        if receipt_path.is_symlink() or receipt_path.resolve() != receipt_path:
            raise StorageError('REGISTRY_PREPARED_RECEIPT_UNSAFE')
        # A competing resume may have committed after the caller observed no
        # marker. Reconcile its exact marker rather than executing it again.
        with read_database(manager.source) as db:
            db.execute('BEGIN')
            row = db.execute('SELECT value FROM schema_metadata WHERE key=?', (_marker_key(task_id),)).fetchone()
            if row is not None:
                marker = json.loads(row[0])
                identity = database_identity(db)
                if (marker.get('format') != 'ACTION_REGISTRY_APPROVAL_COMMIT_V1' or
                    marker.get('task_id') != task_id or marker.get('database_id') != identity['metadata'].get('database_id') or
                    marker.get('base_commit_id') != batch.base_commit_id or marker.get('payload_hash') != batch.payload_hash or
                    marker.get('evidence_hash') != batch.evidence_hash or marker.get('sequence') != prior + 1):
                    raise StorageError('REGISTRY_PREPARED_MARKER_MISMATCH')
                if expected_kind == 'ingest':
                    _validate_ingest_source(db, request, restored=True)
                else:
                    _validate_claim_request(db, staging, request)
                    _validate_restored_claim(db, request, result)
                if receipt_path.exists():
                    if _json(receipt_path) != marker:
                        raise StorageError('REGISTRY_APPROVAL_RECEIPT_MISMATCH')
                else:
                    try:
                        _publish_json(receipt_path, marker)
                    except OSError:
                        return {'status':'COMMITTED_RECEIPT_PENDING', result_key:result, **marker}
                return {'status':'ALREADY_COMMITTED', result_key:result, **marker}
        if receipt_path.exists():
            raise StorageError('REGISTRY_PREPARED_ALREADY_HAS_RECEIPT')
        backup_id = descriptor.get('base_backup_id')
        if backup_id not in manager._current():
            raise StorageError('REGISTRY_PREPARED_BACKUP_UNAVAILABLE')
        backup = manager.verify(backup_id)
        if backup.get('file_sha256') != descriptor.get('base_backup_sha256'):
            raise StorageError('REGISTRY_PREPARED_BACKUP_CHANGED')
        delta_path = batch.directory / attachment_filename(descriptor.get('sha256'))
        with connect(manager.source) as db:
            db.execute('BEGIN IMMEDIATE')
            identity = database_identity(db)
            seq_row = db.execute("SELECT value FROM schema_metadata WHERE key='registry_approval_sequence'").fetchone()
            try:
                current = int(seq_row[0]) if seq_row else 0
            except (ValueError, TypeError) as exc:
                raise StorageError('REGISTRY_PREPARED_SEQUENCE_INVALID') from exc
            if (identity['commit_id'] != batch.base_commit_id or
                identity['metadata'].get('database_id') != backup['database_id'] or current != prior or
                db.execute('SELECT 1 FROM schema_metadata WHERE key=?', (_marker_key(task_id),)).fetchone() or
                registry_state_fingerprint(db) != prestate):
                raise StorageError('REGISTRY_PREPARED_BASELINE_CHANGED')
            if expected_kind == 'ingest':
                _validate_ingest_source(db, request)
            else:
                _validate_claim_request(db, staging, request)
            apply_registry_delta(db, delta_path, expected_sha256=descriptor['sha256'], intermediate_fingerprint=prestate)
            if expected_kind == 'ingest':
                _validate_ingest_source(db, request, restored=True)
            else:
                _validate_claim_request(db, staging, request)
                _validate_restored_claim(db, request, result)
            marker = {'format':'ACTION_REGISTRY_APPROVAL_COMMIT_V1', 'task_id':task_id,
                      'database_id':backup['database_id'], 'base_commit_id':identity['commit_id'],
                      'payload_hash':batch.payload_hash, 'evidence_hash':batch.evidence_hash, 'sequence':prior + 1}
            db.execute('INSERT INTO schema_metadata(key,value) VALUES(?,?)', (_marker_key(task_id), json.dumps(marker, sort_keys=True)))
            db.execute("INSERT INTO schema_metadata(key,value) VALUES('registry_approval_sequence',?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(prior + 1),))
            db.commit()
        try:
            _publish_json(receipt_path, marker)
            status = 'COMMITTED'
        except OSError:
            status = 'COMMITTED_RECEIPT_PENDING'
    return {'status':status, result_key:result, **marker}


def resume_prepared_candidate(manager: BackupManager, task_id: str) -> dict:
    """Commit an exact prepared candidate only if every precondition is unchanged.

    This is experimental and intentionally limited to provider-backed
    candidates with frozen knowledge; other prepared task types fail closed.
    """
    from .registry_state_fingerprint import registry_state_fingerprint
    staging = BatchStagingManager(manager.root / 'registry_tasks')
    with _exclusive_lock(manager.root / 'locks' / 'backup.lock'):
        batch = staging.read(task_id)
        payload = _json(batch.directory / 'payload.json')
        request, result = payload.get('candidate_request'), payload.get('candidate_result')
        descriptor, prestate = payload.get('delta') or {}, payload.get('prepared_prestate')
        prior = payload.get('prepared_prior_sequence')
        if (batch.source_type != 'REGISTRY_APPROVAL_TASK' or payload.get('actor') != 'service:workflow-v2-candidate' or
            not isinstance(request, dict) or not isinstance(result, dict) or not isinstance(prestate, dict) or
            type(prior) is not int or prior < 0 or not request.get('knowledge_snapshot') or
            (request.get('provider') or {}).get('is_external') is not True):
            raise StorageError('CANDIDATE_PREPARED_EVIDENCE_INVALID')
        receipt_path = batch.directory / 'registry_committed.json'
        if receipt_path.exists():
            raise StorageError('CANDIDATE_PREPARED_ALREADY_HAS_RECEIPT')
        backup_id = descriptor.get('base_backup_id')
        if backup_id not in manager._current():
            raise StorageError('CANDIDATE_PREPARED_BACKUP_UNAVAILABLE')
        backup = manager.verify(backup_id)
        if backup.get('file_sha256') != descriptor.get('base_backup_sha256'):
            raise StorageError('CANDIDATE_PREPARED_BACKUP_CHANGED')
        artifacts = {digest:batch.directory / attachment_filename(digest) for digest in payload.get('candidate_artifacts') or []}
        delta_path = batch.directory / attachment_filename(descriptor.get('sha256'))
        with connect(manager.source) as db:
            db.execute('BEGIN IMMEDIATE')
            identity = database_identity(db)
            current_seq = db.execute("SELECT value FROM schema_metadata WHERE key='registry_approval_sequence'").fetchone()
            try:
                current_seq = int(current_seq[0]) if current_seq else 0
            except (ValueError, TypeError) as exc:
                raise StorageError('CANDIDATE_PREPARED_SEQUENCE_INVALID') from exc
            if (identity['commit_id'] != batch.base_commit_id or
                identity['metadata'].get('database_id') != backup['database_id'] or current_seq != prior or
                db.execute('SELECT 1 FROM schema_metadata WHERE key=?', (_marker_key(task_id),)).fetchone() or
                registry_state_fingerprint(db) != prestate):
                raise StorageError('CANDIDATE_PREPARED_BASELINE_CHANGED')
            _validate_candidate_task(db, staging, request, artifacts)
            apply_registry_delta(db, delta_path, expected_sha256=descriptor['sha256'], intermediate_fingerprint=prestate)
            _validate_candidate_task(db, staging, request, artifacts, restored=True)
            _validate_restored_candidate(db, request, result)
            marker = {'format':'ACTION_REGISTRY_APPROVAL_COMMIT_V1', 'task_id':task_id,
                      'database_id':backup['database_id'], 'base_commit_id':identity['commit_id'],
                      'payload_hash':batch.payload_hash, 'evidence_hash':batch.evidence_hash, 'sequence':prior + 1}
            db.execute('INSERT INTO schema_metadata(key,value) VALUES(?,?)', (_marker_key(task_id), json.dumps(marker, sort_keys=True)))
            db.execute("INSERT INTO schema_metadata(key,value) VALUES('registry_approval_sequence',?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(prior + 1),))
            db.commit()
        try:
            _publish_json(receipt_path, marker)
            status = 'COMMITTED'
        except OSError:
            status = 'COMMITTED_RECEIPT_PENDING'
    return {'status':status, 'candidate_result':result, **marker}


def resume_prepared_outcome(manager: BackupManager, task_id: str) -> dict:
    """Commit only a provable, unchanged prepared provider/QA outcome."""
    from .registry_state_fingerprint import registry_state_fingerprint
    staging = BatchStagingManager(manager.root / 'registry_tasks')
    with _exclusive_lock(manager.root / 'locks' / 'backup.lock'):
        batch = staging.read(task_id)
        payload = _json(batch.directory / 'payload.json')
        request, result = payload.get('outcome_request'), payload.get('outcome_result')
        descriptor, prestate = payload.get('delta') or {}, payload.get('prepared_prestate')
        prior = payload.get('prepared_prior_sequence')
        if (batch.source_type != 'REGISTRY_APPROVAL_TASK' or payload.get('actor') != 'service:workflow-v2-outcome' or
            not isinstance(request, dict) or request.get('cause') not in {'PROVIDER_TERMINAL','QA_REJECTION','NO_RESOLUTION'} or
            not isinstance(result, dict) or not isinstance(prestate, dict) or type(prior) is not int or prior < 0):
            raise StorageError('QUEUE_OUTCOME_PREPARED_EVIDENCE_INVALID')
        receipt_path = batch.directory / 'registry_committed.json'
        if receipt_path.exists():
            raise StorageError('QUEUE_OUTCOME_PREPARED_ALREADY_HAS_RECEIPT')
        backup_id = descriptor.get('base_backup_id')
        if backup_id not in manager._current():
            raise StorageError('QUEUE_OUTCOME_PREPARED_BACKUP_UNAVAILABLE')
        backup = manager.verify(backup_id)
        if backup.get('file_sha256') != descriptor.get('base_backup_sha256'):
            raise StorageError('QUEUE_OUTCOME_PREPARED_BACKUP_CHANGED')
        artifacts = {digest:batch.directory / attachment_filename(digest) for digest in payload.get('outcome_artifacts') or []}
        delta_path = batch.directory / attachment_filename(descriptor.get('sha256'))
        with connect(manager.source) as db:
            db.execute('BEGIN IMMEDIATE')
            identity = database_identity(db)
            seq_row = db.execute("SELECT value FROM schema_metadata WHERE key='registry_approval_sequence'").fetchone()
            try:
                current_seq = int(seq_row[0]) if seq_row else 0
            except (ValueError, TypeError) as exc:
                raise StorageError('QUEUE_OUTCOME_PREPARED_SEQUENCE_INVALID') from exc
            if (identity['commit_id'] != batch.base_commit_id or
                identity['metadata'].get('database_id') != backup['database_id'] or current_seq != prior or
                db.execute('SELECT 1 FROM schema_metadata WHERE key=?', (_marker_key(task_id),)).fetchone() or
                registry_state_fingerprint(db) != prestate):
                raise StorageError('QUEUE_OUTCOME_PREPARED_BASELINE_CHANGED')
            _validate_outcome_claim(db, staging, request)
            _validate_outcome_provider(db, staging, request, artifacts)
            qa = _validate_outcome_evidence(db, staging, request, artifacts)
            if qa != result.get('qa_evidence'):
                raise StorageError('QUEUE_OUTCOME_QA_RESTORED_MISMATCH')
            apply_registry_delta(db, delta_path, expected_sha256=descriptor['sha256'], intermediate_fingerprint=prestate)
            _validate_outcome_claim(db, staging, request, restored=True)
            _validate_restored_outcome(db, request, result)
            _validate_restored_outcome_provider(db, staging, payload, batch)
            if _validate_outcome_evidence(db, staging, request, artifacts, restored=True) != result.get('qa_evidence'):
                raise StorageError('QUEUE_OUTCOME_QA_RESTORED_MISMATCH')
            marker = {'format':'ACTION_REGISTRY_APPROVAL_COMMIT_V1', 'task_id':task_id,
                      'database_id':backup['database_id'], 'base_commit_id':identity['commit_id'],
                      'payload_hash':batch.payload_hash, 'evidence_hash':batch.evidence_hash, 'sequence':prior + 1}
            db.execute('INSERT INTO schema_metadata(key,value) VALUES(?,?)', (_marker_key(task_id), json.dumps(marker, sort_keys=True)))
            db.execute("INSERT INTO schema_metadata(key,value) VALUES('registry_approval_sequence',?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(prior + 1),))
            db.commit()
        try:
            _publish_json(receipt_path, marker)
            status = 'COMMITTED'
        except OSError:
            status = 'COMMITTED_RECEIPT_PENDING'
    return {'status':status, 'outcome_result':result, **marker}


def resume_prepared_candidate_batch(manager: BackupManager, task_id: str) -> dict:
    """Replay one unchanged, fully evidenced prepared candidate batch atomically."""
    from .registry_state_fingerprint import registry_state_fingerprint
    staging = BatchStagingManager(manager.root / 'registry_tasks')
    with _exclusive_lock(manager.root / 'locks' / 'backup.lock'):
        batch = staging.read(task_id)
        payload = _json(batch.directory / 'payload.json')
        requests = _expand_candidate_batch(payload.get('candidate_batch_request'))
        results = payload.get('candidate_batch_results')
        descriptor, prestate = payload.get('delta') or {}, payload.get('prepared_prestate')
        prior = payload.get('prepared_prior_sequence')
        if (batch.source_type != 'REGISTRY_APPROVAL_TASK' or payload.get('actor') != 'service:workflow-v2-candidate-batch' or
            not isinstance(results, list) or len(results) != len(requests) or not isinstance(prestate, dict) or
            type(prior) is not int or prior < 0 or
            any(not request.get('knowledge_snapshot') or
                ((request.get('provider') or {}).get('is_external') is not True and
                 request.get('local_resolution_proof') != 'SQLITE_SNAPSHOT_RESOLVER_V1')
                for request in requests)):
            raise StorageError('CANDIDATE_BATCH_PREPARED_EVIDENCE_INVALID')
        receipt_path = batch.directory / 'registry_committed.json'
        if receipt_path.exists():
            raise StorageError('CANDIDATE_BATCH_PREPARED_ALREADY_HAS_RECEIPT')
        backup_id = descriptor.get('base_backup_id')
        if backup_id not in manager._current():
            raise StorageError('CANDIDATE_BATCH_PREPARED_BACKUP_UNAVAILABLE')
        backup = manager.verify(backup_id)
        if backup.get('file_sha256') != descriptor.get('base_backup_sha256'):
            raise StorageError('CANDIDATE_BATCH_PREPARED_BACKUP_CHANGED')
        artifacts = {digest:batch.directory / attachment_filename(digest) for digest in payload.get('candidate_artifacts') or []}
        delta_path = batch.directory / attachment_filename(descriptor.get('sha256'))
        with connect(manager.source) as db:
            db.execute('BEGIN IMMEDIATE')
            identity = database_identity(db)
            seq_row = db.execute("SELECT value FROM schema_metadata WHERE key='registry_approval_sequence'").fetchone()
            try:
                current_seq = int(seq_row[0]) if seq_row else 0
            except (ValueError, TypeError) as exc:
                raise StorageError('CANDIDATE_BATCH_PREPARED_SEQUENCE_INVALID') from exc
            if (identity['commit_id'] != batch.base_commit_id or
                identity['metadata'].get('database_id') != backup['database_id'] or current_seq != prior or
                db.execute('SELECT 1 FROM schema_metadata WHERE key=?', (_marker_key(task_id),)).fetchone() or
                registry_state_fingerprint(db) != prestate):
                raise StorageError('CANDIDATE_BATCH_PREPARED_BASELINE_CHANGED')
            cache = {}
            for request in requests:
                _validate_candidate_task(db, staging, request, artifacts, knowledge_cache=cache)
            apply_registry_delta(db, delta_path, expected_sha256=descriptor['sha256'], intermediate_fingerprint=prestate)
            cache = {}
            for request, result in zip(requests, results):
                _validate_candidate_task(db, staging, request, artifacts, restored=True, knowledge_cache=cache)
                _validate_restored_candidate(db, request, result)
            marker = {'format':'ACTION_REGISTRY_APPROVAL_COMMIT_V1', 'task_id':task_id,
                      'database_id':backup['database_id'], 'base_commit_id':identity['commit_id'],
                      'payload_hash':batch.payload_hash, 'evidence_hash':batch.evidence_hash, 'sequence':prior + 1}
            db.execute('INSERT INTO schema_metadata(key,value) VALUES(?,?)', (_marker_key(task_id), json.dumps(marker, sort_keys=True)))
            db.execute("INSERT INTO schema_metadata(key,value) VALUES('registry_approval_sequence',?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(prior + 1),))
            db.commit()
        try:
            _publish_json(receipt_path, marker)
            status = 'COMMITTED'
        except OSError:
            status = 'COMMITTED_RECEIPT_PENDING'
    return {'status':status, 'candidate_batch_results':results, **marker}


def plan_approval_tasks(snapshot_db, staging: BatchStagingManager) -> dict:
    """Reconcile staged tasks with a snapshot without inferring unconfirmed commits."""
    identity = database_identity(snapshot_db)
    rows = snapshot_db.execute("SELECT key,value FROM schema_metadata WHERE key LIKE 'registry_approval_task:%'").fetchall()
    covered = {}
    for key, value in rows:
        marker = json.loads(value)
        task_id = marker.get('task_id')
        if (key != _marker_key(task_id) or marker.get('format') != 'ACTION_REGISTRY_APPROVAL_COMMIT_V1' or
            marker.get('database_id') != identity['metadata'].get('database_id') or
            type(marker.get('sequence')) is not int or marker['sequence'] < 1):
            raise StorageError('REGISTRY_APPROVAL_SNAPSHOT_MARKER_INVALID')
        covered[task_id] = marker
    raw_seq = identity['metadata'].get('registry_approval_sequence', '0')
    try:
        seq = int(raw_seq)
    except (TypeError, ValueError) as exc:
        raise StorageError('REGISTRY_APPROVAL_SEQUENCE_INVALID') from exc
    if seq < 0 or sorted(item['sequence'] for item in covered.values()) != list(range(1, seq + 1)):
        raise StorageError('REGISTRY_APPROVAL_SNAPSHOT_SEQUENCE_GAP')
    staged = {}
    if staging.root.is_dir():
        for directory in sorted(staging.root.iterdir()):
            if not re.fullmatch(r'[a-f0-9]{64}', directory.name):
                continue
            manifest = _json(directory / 'batch_manifest.json')
            task_id = manifest.get('batch_id')
            if staging._directory(task_id) != directory:
                raise StorageError('STORAGE_STAGED_BATCH_DIRECTORY_MISMATCH')
            if task_id in covered:
                from .registry_covered_task import read_covered_registry_task
                batch = read_covered_registry_task(snapshot_db, staging, task_id)
            else:
                batch = staging.read(task_id)
            staged[task_id] = batch
    if set(covered) - set(staged):
        raise StorageError('REGISTRY_APPROVAL_COVERED_EVIDENCE_MISSING')
    confirmed, unconfirmed = [], []
    for task_id, batch in staged.items():
        if batch.source_type != 'REGISTRY_APPROVAL_TASK':
            raise StorageError('REGISTRY_APPROVAL_SOURCE_TYPE_INVALID')
        receipt_file = batch.directory / 'registry_committed.json'
        marker = _json(receipt_file) if receipt_file.is_file() else covered.get(task_id)
        if marker is None:
            unconfirmed.append(task_id)
            continue
        if (marker.get('format') != 'ACTION_REGISTRY_APPROVAL_COMMIT_V1' or marker.get('task_id') != task_id or
            marker.get('database_id') != identity['metadata'].get('database_id') or
            marker.get('base_commit_id') != batch.base_commit_id or marker.get('payload_hash') != batch.payload_hash or
            marker.get('evidence_hash') != batch.evidence_hash or type(marker.get('sequence')) is not int or
            marker['sequence'] < 1):
            raise StorageError('REGISTRY_APPROVAL_RECEIPT_MISMATCH')
        if task_id in covered:
            if covered[task_id] != marker:
                raise StorageError('REGISTRY_APPROVAL_COVERAGE_MISMATCH')
        else:
            payload = _json(batch.directory / 'payload.json')
            if payload.get('delegated_grant') is not None:
                from ..localization.delegated_approval import validate_delegation
                validate_delegation(payload['delegated_grant'], payload.get('actor'))
            confirmed.append(marker)
    confirmed.sort(key=lambda item:item['sequence'])
    if [item['sequence'] for item in confirmed] != list(range(seq + 1, seq + 1 + len(confirmed))):
        raise StorageError('REGISTRY_APPROVAL_SEQUENCE_GAP')
    return {'covered_sequence':seq, 'confirmed':confirmed, 'unconfirmed':sorted(unconfirmed)}
