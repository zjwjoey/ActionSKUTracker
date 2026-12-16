"""CI_SAFE: non-provider source evidence uses the current SQLite snapshot."""
import json

import pytest

from action_tracker.database.connection import connect
from action_tracker.localization.engine import LocalizationEngine
from action_tracker.localization.knowledge import KnowledgeLoader
from action_tracker.localization.hashes import value_hash
from action_tracker.localization.registry.repository import LocalizationRegistry
from action_tracker.localization.resolver import TranslationResolver
from action_tracker.operations.local_resolution_evidence import validate_local_resolution
from action_tracker.operations.storage_foundation import StorageError
from test_candidate_batch import prepared_batch


def test_local_resolution_replays_and_rejects_changed_target(tmp_path):
    path, _, _, batch = prepared_batch(tmp_path)
    directory = batch['knowledge_snapshot']['source_directory']
    engine = LocalizationEngine(knowledge=KnowledgeLoader(directory).load())
    item = next(c['item'] for c in batch['candidates'] if c['item']['requested_fields'] == 'spec')
    with connect(path) as db:
        fields = json.loads(db.execute('SELECT source_fields_json FROM translation_source_versions WHERE official_sku=?',
                                      (item['official_sku'],)).fetchone()[0])
        record = {'sku':item['official_sku'], **fields}
        plan = engine.resolve(record)
        db.execute('''INSERT INTO translation_memory_entries(tm_id,source_language,target_language,source_text,
                      target_text,source_hash,field_name,family_id,context_key,approval_status,created_at)
                      VALUES(?,?,?,?,?,?,?,?,?,?,?)''', ('tm-1','es','zh','2 unidades','2件',value_hash('2 unidades'),
                      'spec',plan.context.family_id,plan.context.context_key,'APPROVED','2026-01-01'))
    registry = LocalizationRegistry(path, role='PRIMARY')
    resolver = TranslationResolver(db_path=path, registry=registry, engine=engine)
    with connect(path) as db:
        resolved = resolver.resolve_field(record, 'spec', allow_provider=False, context=plan.context)
        assert resolved.value and resolved.source not in {'missing', 'fallback_es'}
        req = {'item':item, 'target':resolved.value, 'terminology':[],
               'provider':{'is_external':False, 'provenance':{'resolution_source':resolved.source.upper()}},
               'local_resolution_proof':'SQLITE_SNAPSHOT_RESOLVER_V1'}
        validate_local_resolution(db, engine, req)
        with pytest.raises(StorageError, match='LOCAL_RESOLUTION_TARGET_MISMATCH'):
            validate_local_resolution(db, engine, {**req, 'target':'不匹配'})
        with pytest.raises(StorageError, match='LOCAL_RESOLUTION_TARGET_MISMATCH'):
            validate_local_resolution(db, engine, {**req, 'provider':{'is_external':False,
                                       'provenance':{'resolution_source':'manual_field_lock'}}})
        db.execute("UPDATE translation_memory_entries SET target_text='3件' WHERE tm_id='tm-1'")
        with pytest.raises(StorageError, match='LOCAL_RESOLUTION_TARGET_MISMATCH'):
            validate_local_resolution(db, engine, req)
    resolver.close()
