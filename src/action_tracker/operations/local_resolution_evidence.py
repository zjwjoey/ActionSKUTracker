"""Re-evaluate non-provider resolution using the caller's SQLite snapshot."""
from __future__ import annotations

import json

from ..localization.contracts import SourceFacts, source_hash
from ..localization.memory.repository import TranslationMemoryRepository
from ..localization.resolver import TranslationResolver
from .candidate_qa_evidence import evaluate_candidate, require_candidate_ready
from .storage_foundation import StorageError


def validate_local_resolution(db, engine, request: dict) -> None:
    """Verify source, priority, value and QA without a second DB connection.

    Manual locks and deterministic post-QA repair are not inferred here.  The
    caller must block those until their evidence can be replayed explicitly.
    """
    item = request.get('item') or {}
    provider = request.get('provider') or {}
    if (request.get('local_resolution_proof') != 'SQLITE_SNAPSHOT_RESOLVER_V1' or
        provider.get('is_external') is not False or request.get('terminology') != []):
        raise StorageError('LOCAL_RESOLUTION_EVIDENCE_INVALID')
    row = db.execute('''SELECT source_fields_json FROM translation_source_versions
                        WHERE official_sku=? AND source_hash=? ORDER BY created_at DESC LIMIT 1''',
                     (item.get('official_sku'), item.get('source_hash'))).fetchone()
    if row is None:
        raise StorageError('LOCAL_RESOLUTION_SOURCE_MISSING')
    try:
        fields = json.loads(row[0])
        if not isinstance(fields, dict) or source_hash(fields) != item['source_hash']:
            raise ValueError('source mismatch')
        record = {'sku':item['official_sku'], **fields}
        facts = SourceFacts.from_record(record)
        field = item['requested_fields']
    except (ValueError, TypeError, KeyError) as exc:
        raise StorageError('LOCAL_RESOLUTION_SOURCE_INVALID') from exc
    resolver = TranslationResolver(engine=engine)
    # The registry and memory must read the transaction being checked, not a
    # separately opened connection that could see a different snapshot.
    resolver.db_path = ':bound-transaction:'
    resolver._registry_conn = db
    resolver._registry_tables_available = True
    resolver.tm = TranslationMemoryRepository(None)
    resolver.tm._conn = db
    plan = engine.resolve(record)
    resolution = resolver.resolve_field(record, field, allow_provider=False, context=getattr(plan, 'context', None))
    provenance = provider.get('provenance') or {}
    if (not resolution.value or resolution.value != request.get('target') or
        str(resolution.source).upper() != str(provenance.get('resolution_source') or '').upper() or
        resolution.source in {'manual_field_lock', 'missing', 'fallback_es'} or facts.source_hash != item['source_hash']):
        raise StorageError('LOCAL_RESOLUTION_TARGET_MISMATCH')
    require_candidate_ready(evaluate_candidate(engine, record, field, resolution.value, terminology=[]))
