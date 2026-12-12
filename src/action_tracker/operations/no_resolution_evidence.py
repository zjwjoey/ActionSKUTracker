"""Replay a saved empty provider response without contacting the provider."""
from dataclasses import asdict
import json
from pathlib import Path

from ..localization.contracts import source_hash
from ..localization.memory.repository import TranslationMemoryRepository
from ..localization.providers.base import TranslationResponse
from ..localization.resolver import TranslationResolver
from ..localization.terminology.repository import TerminologyRepository
from .backup_manager import _json
from .knowledge_snapshot_evidence import _knowledge_hash, load_knowledge_snapshot
from .provider_attempt_evidence import _digest
from .storage_foundation import StorageError, database_identity, sha256_file


def validate_no_resolution(db, staging, request: dict, artifacts: dict) -> dict | None:
    if request.get('cause') != 'NO_RESOLUTION':
        return None
    from .registry_approval_batch import _candidate_engine, _validate_outcome_current_source
    if (request.get('action'), request.get('retry'), request.get('error')) != ('BLOCK', False, 'NO_RESOLUTION'):
        raise StorageError('NO_RESOLUTION_ACTION_INVALID')
    proof, item = request.get('resolution_proof'), request.get('item')
    if not isinstance(proof, dict) or not isinstance(item, dict):
        raise StorageError('NO_RESOLUTION_EVIDENCE_INVALID')
    snapshot = proof.get('knowledge_snapshot') or {}
    if snapshot.get('format') != 'ACTION_KNOWLEDGE_SNAPSHOT_V1' or not isinstance(snapshot.get('files'), list):
        raise StorageError('NO_RESOLUTION_KNOWLEDGE_INVALID')
    knowledge = load_knowledge_snapshot(snapshot['files'], artifacts)
    if knowledge != proof.get('knowledge') or _knowledge_hash(knowledge) != snapshot.get('knowledge_sha256'):
        raise StorageError('NO_RESOLUTION_KNOWLEDGE_INVALID')
    if proof.get('mode') == 'TERMINOLOGY_CONFLICT':
        if proof.get('provider_intent_sha256') or proof.get('provider_result_sha256'):
            raise StorageError('NO_RESOLUTION_EVIDENCE_INVALID')
        _validate_outcome_current_source(db, item)
        row = db.execute('SELECT source_fields_json FROM translation_source_versions WHERE official_sku=? AND source_hash=?',
                         (item['official_sku'], item['source_hash'])).fetchone()
        try:
            fields = json.loads(row[0])
            if source_hash(fields) != item['source_hash']:
                raise ValueError('source mismatch')
        except (TypeError, ValueError, IndexError) as exc:
            raise StorageError('NO_RESOLUTION_EVIDENCE_INVALID') from exc
        class NoProvider:
            def translate(self, candidate):
                raise StorageError('NO_RESOLUTION_PROVIDER_UNEXPECTED')
        engine = _candidate_engine(proof)
        resolver = TranslationResolver(engine=engine, provider=NoProvider())
        resolver.db_path = ':bound-transaction:'
        resolver._registry_conn = db
        resolver._registry_tables_available = True
        resolver.tm = TranslationMemoryRepository(None)
        resolver.tm._conn = db
        resolver.terminology = TerminologyRepository(None)
        resolver.terminology._conn = db
        record = {'sku':item['official_sku'], **fields}
        plan = engine.resolve(record)
        resolution = resolver.resolve_field(record, item['requested_fields'], allow_provider=True, context=getattr(plan, 'context', None))
        conflicts = [asdict(entry) for entry in resolver.terminology.last_conflicts]
        for entry in conflicts:
            entry['target_terms'] = sorted(entry['target_terms'])
            entry['term_ids'] = sorted(entry['term_ids'])
        conflicts.sort(key=lambda entry: (entry['source_term'], entry['specificity'], entry['priority'], entry['term_ids']))
        if resolution.value or resolution.source != 'terminology_conflict' or not conflicts:
            raise StorageError('NO_RESOLUTION_CONFLICT_CHANGED')
        return {'format':'ACTION_TERMINOLOGY_CONFLICT_EVIDENCE_V1', 'conflicts_sha256':_digest({'conflicts':conflicts}),
                'knowledge_sha256':snapshot['knowledge_sha256']}
    if proof.get('mode') not in {None, 'PROVIDER_EMPTY'}:
        raise StorageError('NO_RESOLUTION_EVIDENCE_INVALID')
    intent_id, result_id = proof.get('provider_intent_sha256'), proof.get('provider_result_sha256')
    if not intent_id or not result_id or intent_id == result_id or intent_id not in artifacts or result_id not in artifacts:
        raise StorageError('NO_RESOLUTION_PROVIDER_EVIDENCE_MISSING')
    paths = [Path(artifacts[intent_id]), Path(artifacts[result_id])]
    if any(not p.is_file() or p.is_symlink() or sha256_file(p) != digest for p, digest in zip(paths, (intent_id, result_id))):
        raise StorageError('NO_RESOLUTION_PROVIDER_EVIDENCE_CHANGED')
    intent, result = (_json(path) for path in paths)
    binding, submitted, response = intent.get('binding') or {}, intent.get('request') or {}, result.get('result') or {}
    claim = staging.read(request['claim_task_id'])
    claim_payload = _json(claim.directory / 'payload.json')
    queue = db.execute('SELECT claimed_at FROM translation_queue WHERE queue_id=?', (item.get('queue_id'),)).fetchone()
    if (intent.get('format') != 'ACTION_PROVIDER_ATTEMPT_V1' or result.get('format') != 'ACTION_PROVIDER_ATTEMPT_RESULT_V1' or
        result.get('status') != 'SUCCESS' or intent.get('attempt_id') != result.get('attempt_id') or
        binding.get('queue_id') != item.get('queue_id') or binding.get('claim_task_id') != request['claim_task_id'] or
        binding.get('claim_payload_hash') != claim.payload_hash or binding.get('database_id') != database_identity(db)['metadata'].get('database_id') or
        binding.get('source_commit_id') != (claim_payload.get('claim_request') or {}).get('source_commit_id') or
        queue is None or not queue[0] or binding.get('claimed_at') != queue[0] or
        binding.get('phase') != 'initial' or binding.get('attempt_number') != 1 or
        binding.get('knowledge_sha256') != snapshot['knowledge_sha256'] or
        intent.get('request_sha256') != _digest(submitted) or result.get('request_sha256') != intent.get('request_sha256') or
        result.get('result_sha256') != _digest(response) or response.get('source_hash') != item.get('source_hash')):
        raise StorageError('NO_RESOLUTION_PROVIDER_EVIDENCE_INVALID')
    _validate_outcome_current_source(db, item)
    row = db.execute('SELECT source_fields_json FROM translation_source_versions WHERE official_sku=? AND source_hash=?',
                     (item['official_sku'], item['source_hash'])).fetchone()
    try:
        fields = json.loads(row[0])
        if source_hash(fields) != item['source_hash']:
            raise ValueError('source mismatch')
        frozen = TranslationResponse(**response)
    except (TypeError, ValueError, IndexError) as exc:
        raise StorageError('NO_RESOLUTION_EVIDENCE_INVALID') from exc
    class FrozenProvider:
        provider = intent.get('provider')
        model = intent.get('model')
        calls = 0
        def translate(self, candidate):
            self.calls += 1
            if self.calls != 1 or _digest(asdict(candidate)) != intent['request_sha256']:
                raise StorageError('NO_RESOLUTION_REQUEST_CHANGED')
            return frozen
    provider = FrozenProvider()
    engine = _candidate_engine(proof)
    resolver = TranslationResolver(engine=engine, provider=provider)
    resolver.db_path = ':bound-transaction:'
    resolver._registry_conn = db
    resolver._registry_tables_available = True
    resolver.tm = TranslationMemoryRepository(None)
    resolver.tm._conn = db
    resolver.terminology = TerminologyRepository(None)
    resolver.terminology._conn = db
    record = {'sku':item['official_sku'], **fields}
    plan = engine.resolve(record)
    resolution = resolver.resolve_field(record, item['requested_fields'], allow_provider=True, context=getattr(plan, 'context', None))
    if resolution.value or resolution.source != 'missing' or provider.calls != 1:
        raise StorageError('NO_RESOLUTION_RESULT_CHANGED')
    return {'format':'ACTION_NO_RESOLUTION_EVIDENCE_V1', 'intent_sha256':intent_id,
            'result_sha256':result_id, 'knowledge_sha256':snapshot['knowledge_sha256']}
