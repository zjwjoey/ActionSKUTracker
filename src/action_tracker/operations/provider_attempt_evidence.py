"""Experimental durable provider-attempt evidence for isolated recovery work.

An intent without a result is deliberately indeterminate: retrying the same
slot must not silently send a possibly paid request a second time.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict, is_dataclass
from pathlib import Path

from ..localization.providers.base import ProviderError, TranslationRequest, TranslationResponse
from .backup_manager import _exclusive_lock, _json, _publish_json
from .storage_foundation import StorageError, sha256_file


def _digest(value: dict) -> str:
    try:
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf8')
    except (TypeError, ValueError) as exc:
        raise StorageError('PROVIDER_ATTEMPT_PAYLOAD_INVALID') from exc
    if len(raw) > 8 * 1024 * 1024:
        raise StorageError('PROVIDER_ATTEMPT_PAYLOAD_TOO_LARGE')
    return hashlib.sha256(raw).hexdigest()


def _read_evidence(path: Path) -> dict:
    try:
        value = _json(path)
    except (OSError, ValueError, TypeError, StorageError) as exc:
        raise StorageError('PROVIDER_ATTEMPT_EVIDENCE_ERROR') from exc
    if not isinstance(value, dict):
        raise StorageError('PROVIDER_ATTEMPT_EVIDENCE_ERROR')
    return value


def _persist_evidence(path: Path, value: dict) -> None:
    try:
        _publish_json(path, value)
    except (OSError, ValueError, TypeError) as exc:
        raise StorageError('PROVIDER_ATTEMPT_EVIDENCE_WRITE_FAILED') from exc


class DurableProviderAttempt:
    """Record one exact attempt before making a provider call, and its result."""
    def __init__(self, root: Path, provider, *, attempt_id: str, request_scope: dict | None = None,
                 binding: dict | None = None, guard=None):
        if not isinstance(attempt_id, str) or not attempt_id or len(attempt_id) > 500:
            raise StorageError('PROVIDER_ATTEMPT_ID_INVALID')
        self.root = Path(root).resolve()
        self.provider = getattr(provider, 'provider', None)
        self.model = getattr(provider, 'model', None)
        self._provider = provider
        self.attempt_id = attempt_id
        self._request_scope = request_scope
        self._binding = binding
        self._guard = guard
        self.provider_calls = 0
        self.directory = self.root / hashlib.sha256(attempt_id.encode()).hexdigest()

    def _check_guard(self) -> None:
        if self._guard is None:
            return
        try:
            self._guard()
        except StorageError:
            raise
        except Exception as exc:
            raise StorageError('PROVIDER_ATTEMPT_EVIDENCE_ERROR') from exc

    def export_evidence(self) -> dict:
        """Verify a completed scoped attempt and expose immutable attachment hashes.

        These files are evidence, not a QA approval. A future candidate task
        must recheck QA and copy the files into its own durable staging bundle.
        """
        if self._request_scope is None or self._binding is None or self._guard is None:
            raise StorageError('PROVIDER_ATTEMPT_BINDING_REQUIRED')
        if self.directory.is_symlink() or self.directory.resolve() != self.directory or not self.directory.is_dir():
            raise StorageError('PROVIDER_ATTEMPT_PATH_UNSAFE')
        paths = (self.directory / 'intent.json', self.directory / 'result.json')
        if any(path.is_symlink() or path.resolve() != path or not path.is_file() for path in paths):
            raise StorageError('PROVIDER_ATTEMPT_EVIDENCE_MISSING')
        with _exclusive_lock(self.directory / 'attempt.lock'):
            self._check_guard()
            intent, result = (_read_evidence(path) for path in paths)
            request = intent.get('request')
            body = result.get('result')
            if (intent.get('format') != 'ACTION_PROVIDER_ATTEMPT_V1' or
                intent.get('attempt_id') != self.attempt_id or intent.get('binding') != self._binding or
                intent.get('provider') != self.provider or intent.get('model') != self.model or
                not isinstance(request, dict) or intent.get('request_sha256') != _digest(request) or
                result.get('format') != 'ACTION_PROVIDER_ATTEMPT_RESULT_V1' or
                result.get('attempt_id') != self.attempt_id or result.get('request_sha256') != intent.get('request_sha256') or
                not isinstance(body, dict) or result.get('result_sha256') != _digest(body) or
                result.get('status') not in {'SUCCESS', 'TERMINAL_ERROR'}):
                raise StorageError('PROVIDER_ATTEMPT_RESULT_DAMAGED')
            if (request.get('sku') != self._request_scope['sku'] or
                request.get('source_hash') != self._request_scope['source_hash'] or
                request.get('requested_fields') != [self._request_scope['field']]):
                raise StorageError('PROVIDER_ATTEMPT_CLAIM_SCOPE_CHANGED')
            try:
                frozen = TranslationRequest(**request)
            except (TypeError, ValueError) as exc:
                raise StorageError('PROVIDER_ATTEMPT_RESULT_DAMAGED') from exc
            if frozen.source_text != self._request_scope['source_text']:
                raise StorageError('PROVIDER_ATTEMPT_CLAIM_SCOPE_CHANGED')
            if result['status'] == 'SUCCESS' and body.get('source_hash') != self._request_scope['source_hash']:
                raise StorageError('PROVIDER_ATTEMPT_RESULT_DAMAGED')
            attachments = {sha256_file(path):path for path in paths}
            if (len(attachments) != len(paths) or _read_evidence(paths[0]) != intent or
                _read_evidence(paths[1]) != result or
                any(sha256_file(path) != digest for digest, path in attachments.items())):
                raise StorageError('PROVIDER_ATTEMPT_EVIDENCE_CHANGED')
            self._check_guard()
            return {'attempt_id':self.attempt_id, 'status':result['status'], 'binding':dict(self._binding),
                    'request_sha256':intent['request_sha256'], 'result_sha256':result['result_sha256'],
                    'attachments':attachments}

    def translate(self, request: TranslationRequest) -> TranslationResponse:
        try:
            return self._translate(request)
        except (StorageError, ProviderError):
            raise
        except Exception as exc:
            # Once an intent exists, an unexpected failure has an unknown
            # outcome. Never let the worker turn it into an ordinary retry.
            raise StorageError('PROVIDER_ATTEMPT_OUTCOME_UNKNOWN') from exc

    def _translate(self, request: TranslationRequest) -> TranslationResponse:
        if not isinstance(request, TranslationRequest) or not is_dataclass(request):
            raise StorageError('PROVIDER_ATTEMPT_REQUEST_INVALID')
        if self._request_scope is not None:
            scope = self._request_scope
            if (request.sku != scope['sku'] or request.source_hash != scope['source_hash'] or
                tuple(request.requested_fields) != (scope['field'],) or request.source_text != scope['source_text']):
                raise StorageError('PROVIDER_ATTEMPT_CLAIM_SCOPE_CHANGED')
        payload = asdict(request)
        request_digest = _digest(payload)
        payload = json.loads(json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False))
        intent = {'format':'ACTION_PROVIDER_ATTEMPT_V1', 'attempt_id':self.attempt_id,
                  'request_sha256':request_digest, 'request':payload,
                  'provider':self.provider, 'model':self.model, 'binding':self._binding}
        if self.directory.is_symlink() or self.directory.resolve() != self.directory:
            raise StorageError('PROVIDER_ATTEMPT_PATH_UNSAFE')
        self.directory.mkdir(parents=True, exist_ok=True)
        if any(path.is_symlink() or path.resolve() != path for path in
               (self.directory / 'attempt.lock', self.directory / 'intent.json', self.directory / 'result.json')):
            raise StorageError('PROVIDER_ATTEMPT_PATH_UNSAFE')
        with _exclusive_lock(self.directory / 'attempt.lock'):
            self._check_guard()
            intent_path, result_path = self.directory / 'intent.json', self.directory / 'result.json'
            if intent_path.exists():
                if not result_path.exists():
                    raise StorageError('PROVIDER_ATTEMPT_OUTCOME_UNKNOWN')
                if _read_evidence(intent_path) != intent:
                    raise StorageError('PROVIDER_ATTEMPT_SCOPE_CHANGED')
                result = _read_evidence(result_path)
                if (result.get('format') != 'ACTION_PROVIDER_ATTEMPT_RESULT_V1' or
                    not isinstance(result.get('result'), dict) or
                    result.get('attempt_id') != self.attempt_id or result.get('request_sha256') != request_digest or
                    result.get('result_sha256') != _digest(result.get('result') or {})):
                    raise StorageError('PROVIDER_ATTEMPT_RESULT_DAMAGED')
                if result.get('status') == 'SUCCESS':
                    try:
                        response = TranslationResponse(**result['result'])
                    except (TypeError, ValueError) as exc:
                        raise StorageError('PROVIDER_ATTEMPT_RESULT_DAMAGED') from exc
                    if response.source_hash != request.source_hash or not isinstance(response.fields, Mapping):
                        raise StorageError('PROVIDER_ATTEMPT_RESULT_DAMAGED')
                    return response
                if result.get('status') == 'TERMINAL_ERROR':
                    error = result['result']
                    raise ProviderError(error['code'], error['message'], retryable=False,
                        provider=error.get('provider'), model=error.get('model'),
                        request_hash=error.get('request_hash'), response_hash=error.get('response_hash'),
                        request_id=error.get('request_id'), usage=error.get('usage'),
                        retry_count=error.get('retry_count', 0), latency_ms=error.get('latency_ms'))
                raise StorageError('PROVIDER_ATTEMPT_RESULT_DAMAGED')
            if result_path.exists():
                raise StorageError('PROVIDER_ATTEMPT_INTENT_MISSING')
            _persist_evidence(intent_path, intent)
            try:
                translate = getattr(self._provider, "translate_once", self._provider.translate)
                self.provider_calls += 1
                response = translate(request)
            except ProviderError as exc:
                if exc.retryable:
                    raise StorageError('PROVIDER_ATTEMPT_OUTCOME_UNKNOWN') from exc
                body = {'code':exc.code, 'message':str(exc), 'provider':exc.provider, 'model':exc.model,
                        'request_hash':exc.request_hash, 'response_hash':exc.response_hash,
                        'request_id':exc.request_id, 'usage':exc.usage, 'retry_count':exc.retry_count,
                        'latency_ms':exc.latency_ms}
                _persist_evidence(result_path, {'format':'ACTION_PROVIDER_ATTEMPT_RESULT_V1',
                    'attempt_id':self.attempt_id, 'request_sha256':request_digest,
                    'status':'TERMINAL_ERROR', 'result':body, 'result_sha256':_digest(body)})
                raise
            if (not isinstance(response, TranslationResponse) or response.source_hash != request.source_hash or
                not isinstance(response.fields, Mapping)):
                raise StorageError('PROVIDER_ATTEMPT_RESPONSE_INVALID')
            body = asdict(response)
            _persist_evidence(result_path, {'format':'ACTION_PROVIDER_ATTEMPT_RESULT_V1',
                'attempt_id':self.attempt_id, 'request_sha256':request_digest,
                'status':'SUCCESS', 'result':body, 'result_sha256':_digest(body)})
            self._check_guard()
            return response


def provider_attempt_for_claim(cfg, database: Path, provider, *, claim_task_id: str,
                               queue_id: str, phase: str, attempt_number: int,
                               knowledge_sha256: str | None = None) -> DurableProviderAttempt:
    """Bind a provider slot to an unmodified, confirmed queue claim."""
    from ..localization.contracts import SourceFacts, source_hash
    from .batch_staging import BatchStagingManager, staging_from_config
    from .registry_approval_batch import _marker_key, _validate_claim_request
    from .storage_foundation import database_identity, read_database
    policy = cfg.get('sqlite_backup_v1') or {}
    if (policy.get('exact_daily_replay') is not True or phase not in {'initial', 'repair'} or
        type(attempt_number) is not int or attempt_number != 1 or not queue_id or not claim_task_id or
        (knowledge_sha256 is not None and (not isinstance(knowledge_sha256, str) or len(knowledge_sha256) != 64 or
                                           any(ch not in '0123456789abcdef' for ch in knowledge_sha256)))):
        raise StorageError('PROVIDER_CLAIM_CONTEXT_INVALID')
    batches = staging_from_config(cfg, Path(database))
    if batches is None:
        raise StorageError('PROVIDER_CLAIM_BACKUP_REQUIRED')
    root = batches.root.parent
    staging = BatchStagingManager(root / 'registry_tasks')
    batch = staging.read(claim_task_id)
    receipt_path = batch.directory / 'registry_committed.json'
    if not receipt_path.is_file() or receipt_path.is_symlink():
        raise StorageError('PROVIDER_CLAIM_RECEIPT_MISSING')
    receipt = _read_evidence(receipt_path)
    payload = _read_evidence(batch.directory / 'payload.json')
    claim = payload.get('claim_request')
    claimed = payload.get('claimed')
    matches = [item for item in claimed or [] if isinstance(item, dict) and item.get('queue_id') == queue_id]
    if (batch.source_type != 'REGISTRY_APPROVAL_TASK' or payload.get('actor') != 'service:workflow-v2-queue-claim' or
        receipt.get('format') != 'ACTION_REGISTRY_APPROVAL_COMMIT_V1' or receipt.get('task_id') != claim_task_id or
        receipt.get('payload_hash') != batch.payload_hash or receipt.get('evidence_hash') != batch.evidence_hash or
        not isinstance(claim, dict) or len(matches) != 1):
        raise StorageError('PROVIDER_CLAIM_EVIDENCE_INVALID')
    item = matches[0]
    canonical_fields = {'name', 'cat1', 'cat2', 'spec', 'description', 'details'}
    field = item.get('requested_fields')
    if field not in canonical_fields:
        raise StorageError('PROVIDER_CLAIM_FIELD_INVALID')

    def inspect(expected_claimed_at=None):
        with read_database(Path(database)) as db:
            db.execute('BEGIN')
            marker = db.execute('SELECT value FROM schema_metadata WHERE key=?', (_marker_key(claim_task_id),)).fetchone()
            if (marker is None or json.loads(marker[0]) != receipt or
                receipt.get('database_id') != database_identity(db)['metadata'].get('database_id')):
                raise StorageError('PROVIDER_CLAIM_MARKER_INVALID')
            _validate_claim_request(db, staging, claim)
            row = db.execute('''SELECT official_sku,source_hash,requested_fields,run_id,status,last_error,claimed_at
                FROM translation_queue WHERE queue_id=?''', (queue_id,)).fetchone()
            if (row is None or tuple(row[:4]) != (item.get('official_sku'), item.get('source_hash'), field, claim['source_run_id']) or
                row[4] != 'CLAIMED' or row[5] != claim['worker_id'] or not row[6] or
                (expected_claimed_at is not None and row[6] != expected_claimed_at)):
                raise StorageError('PROVIDER_CLAIM_NO_LONGER_CURRENT')
            source = db.execute('''SELECT source_fields_json FROM translation_source_versions
                WHERE official_sku=? AND source_hash=? ORDER BY created_at DESC LIMIT 1''', (row[0], row[1])).fetchone()
            if source is None:
                raise StorageError('PROVIDER_CLAIM_SOURCE_MISSING')
            facts = json.loads(source[0])
            if not isinstance(facts, dict) or source_hash(facts) != row[1]:
                raise StorageError('PROVIDER_CLAIM_SOURCE_CHANGED')
            record = SourceFacts.from_record({'sku':row[0], **facts})
            source_field = {'name':'name_es', 'cat1':'cat1_es', 'cat2':'cat2_es', 'spec':'spec_es',
                            'description':'desc_es', 'details':'details_es'}[field]
            return row[6], str(getattr(record, source_field) or '')
    claimed_at, text = inspect()
    if not text:
        raise StorageError('PROVIDER_CLAIM_SOURCE_MISSING')
    scope = {'sku':item['official_sku'], 'source_hash':item['source_hash'], 'field':field, 'source_text':text}
    if phase == 'repair':
        prior_key = _digest({'database_id':receipt['database_id'], 'queue_id':queue_id,
                             'phase':'initial', 'attempt_number':1})
        prior_id = 'queue-attempt-' + prior_key
        prior_dir = (root / 'provider_attempts' / hashlib.sha256(prior_id.encode()).hexdigest())
        if prior_dir.exists():
            prior_intent, prior_result = prior_dir / 'intent.json', prior_dir / 'result.json'
            if (prior_dir.is_symlink() or prior_dir.resolve() != prior_dir or
                any(path.is_symlink() or path.resolve() != path for path in (prior_intent, prior_result))):
                raise StorageError('PROVIDER_ATTEMPT_PATH_UNSAFE')
            if not prior_intent.is_file() or not prior_result.is_file():
                raise StorageError('PROVIDER_ATTEMPT_OUTCOME_UNKNOWN')
            prior_request, prior = _read_evidence(prior_intent), _read_evidence(prior_result)
            if (prior_request.get('attempt_id') != prior_id or
                (prior_request.get('binding') or {}).get('queue_id') != queue_id or
                prior.get('attempt_id') != prior_id or
                prior.get('request_sha256') != prior_request.get('request_sha256') or
                prior.get('status') != 'SUCCESS' or not isinstance(prior.get('result'), dict) or
                prior.get('result_sha256') != _digest(prior['result'])):
                raise StorageError('PROVIDER_ATTEMPT_PRIOR_NOT_SUCCESS')
    # Slot identity survives re-claiming the same queue item. Otherwise a
    # stale lease could accidentally resend an earlier indeterminate call.
    key = _digest({'database_id':receipt['database_id'], 'queue_id':queue_id,
                   'phase':phase, 'attempt_number':attempt_number})
    return DurableProviderAttempt(root / 'provider_attempts', provider, attempt_id='queue-attempt-' + key,
                                  request_scope=scope,
                                  binding={'queue_id':queue_id, 'claim_task_id':claim_task_id,
                                           'database_id':receipt['database_id'],
                                           'claim_payload_hash':batch.payload_hash,
                                           'source_commit_id':claim['source_commit_id'], 'claimed_at':claimed_at,
                                           'phase':phase, 'attempt_number':attempt_number,
                                           'knowledge_sha256':knowledge_sha256},
                                  guard=lambda: inspect(claimed_at))
