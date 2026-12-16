"""CI_SAFE: multiple candidate rows share one transaction and recovery batch."""
from datetime import date
from pathlib import Path

import pytest

from action_tracker.database.connection import connect
from action_tracker.database.integration import build_daily_bundle, commit_daily_bundle
from action_tracker.database.storage_ledger import initialize_storage_ledger
from action_tracker.operations import registry_approval_batch as tasks
from action_tracker.operations.backup_manager import BackupManager
from action_tracker.operations.backup_restore import BackupRestoreManager
from action_tracker.operations.batch_recovery import BatchRecovery
from action_tracker.operations.batch_staging import BatchStagingManager
from action_tracker.operations.knowledge_snapshot_evidence import capture_knowledge_snapshot
from action_tracker.operations.registry import committed_registry_records
from action_tracker.operations.registry_state_fingerprint import registry_state_fingerprint
from action_tracker.operations.storage_foundation import StorageError
from test_database_integration import _cfg, _bundle, _status
from action_tracker.localization.engine import LocalizationEngine
from action_tracker.localization.knowledge import KnowledgeLoader
from action_tracker.localization.providers.base import FakeTranslationProvider, TranslationRequest
from action_tracker.operations.provider_attempt_evidence import provider_attempt_for_claim


def prepared_batch(tmp_path):
    cfg = _cfg(tmp_path, mode='SQLITE_PRIMARY')
    quality = _bundle(cfg, run_id='daily-batch')
    record = {'sku':'1001', 'canonical_id':'ACT0001001', 'name_es':'Producto', 'cat1_es':'Hogar',
              'spec_es':'2 unidades', 'current_price':2.5, 'status':'CURRENT'}
    records = {'1001':record}
    statuses = {'1001':_status('1001','ACTIVE'), '1002':_status('1002','MISSING_FIRST',present=False)}
    known = {'1001':{'official_sku':'1001','canonical_id':'ACT0001001','last_status':'ACTIVE'},
             '1002':{'official_sku':'1002','canonical_id':'ACT0001002','last_status':'MISSING','missing_count':'1'}}
    bundle = build_daily_bundle(run_id='daily-batch', observation_date='2026-08-30', qa_state='PASS',
        today_records=records, baseline=records, statuses=statuses, known=known,
        transition={'known':known,'offline':[]}, today_set={'1001'}, observation_complete=True,
        price_events=[], event_events=[], review_rows=[], run_record=quality.run_record, snapshot_path=None)
    head = commit_daily_bundle(cfg, bundle)
    path = cfg['storage']['db_path']
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        initialize_storage_ledger(db)
    manager = BackupManager(path, tmp_path / 'archive', reserve_bytes=0)
    manager.run(date(2026,8,30))
    records = committed_registry_records(cfg, source_run_id='daily-batch', fact_commit_id=head, business_date='2026-08-30')
    cfg['sqlite_backup_v1'] = {'enabled':True, 'source_db':str(path), 'archive_root':str(manager.root),
                                'exact_daily_replay':True, 'reserve_bytes':0}
    source = {'source_ready':True, 'source_commit_id':head, 'fact_commit_id':head,
              'source_run_id':'daily-batch', 'observed_at':'2026-08-30', 'records':records}
    tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
    claim = {'source_run_id':'daily-batch', 'source_commit_id':head, 'ingest_task_id':'ingest',
             'worker_id':'workflow-v2:fixture', 'limit':3}
    items = tasks.run_configured_claim_task(cfg, path, 'claim', claim)['claimed']
    directory = tmp_path / 'dictionary'
    directory.mkdir()
    (directory / 'custom.csv').write_text('source,target\nProducto,商品\n', encoding='utf8')
    snapshot = capture_knowledge_snapshot(directory)
    meta = {key:snapshot[key] for key in ('format','source_directory','files','knowledge_sha256')}
    targets = {'name':'商品', 'cat1':'家居布置', 'spec':'2件'}
    candidates = [{'item':item, 'worker_id':claim['worker_id'], 'claim_task_id':'claim',
                   'target':targets[item['requested_fields']], 'terminology':[],
                   'provider':{'provider':'fixture','model':'fixture','is_external':False}} for item in items]
    assert len(candidates) == 3
    batch = {'knowledge':snapshot['knowledge'], 'knowledge_snapshot':meta,
             'policy_version':'CHINESE_LOCALIZATION_STANDARD_V1', 'candidates':candidates}
    return path, manager, snapshot['attachments'], batch


def test_batch_rejects_unproven_local_candidates(tmp_path):
    path, manager, artifacts, batch = prepared_batch(tmp_path)
    with connect(path) as db:
        baseline = registry_state_fingerprint(db)
    with pytest.raises(StorageError, match='LOCAL_RESOLUTION_EVIDENCE_INVALID'):
        tasks.apply_approval_task(manager, 'batch', [], actor='service:workflow-v2-candidate-batch',
                                 candidate_batch_request=batch, task_artifacts=artifacts)
    with connect(path) as db:
        assert registry_state_fingerprint(db) == baseline


@pytest.mark.parametrize('interruption', ['receipt', 'prepared'])
def test_configured_provider_batch_shares_knowledge_and_backup_check(tmp_path, monkeypatch, interruption):
    import json
    from action_tracker.operations import knowledge_snapshot_evidence as knowledge_module
    path, manager, _, sample = prepared_batch(tmp_path)
    directory = Path(sample['knowledge_snapshot']['source_directory'])
    cfg = {'paths':{'dictionary':str(directory)}, 'sqlite_backup_v1':{'enabled':True, 'source_db':str(path),
           'archive_root':str(manager.root), 'exact_daily_replay':True, 'reserve_bytes':0}}
    engine = LocalizationEngine(knowledge=KnowledgeLoader(directory).load())
    snapshot = capture_knowledge_snapshot(directory)
    fake = FakeTranslationProvider(provider='qwen_mt', model='fixture')
    entries = []
    with connect(path) as db:
        for sample_item in sample['candidates']:
            item, field, target = sample_item['item'], sample_item['item']['requested_fields'], sample_item['target']
            raw = db.execute('SELECT source_fields_json FROM translation_source_versions WHERE official_sku=? AND source_hash=?',
                             (item['official_sku'], item['source_hash'])).fetchone()[0]
            field_map = {'name':'name_es','cat1':'cat1_es','spec':'spec_es'}
            fake.mapping = {field:target}
            attempt = provider_attempt_for_claim(cfg, path, fake, claim_task_id='claim', queue_id=item['queue_id'],
                phase='initial', attempt_number=1, knowledge_sha256=snapshot['knowledge_sha256'])
            response = attempt.translate(TranslationRequest(sku=item['official_sku'], fields={field:json.loads(raw)[field_map[field]]},
                                         requested_fields=(field,), source_hash=item['source_hash']))
            entry = {**sample_item, 'provider':{'provider':response.provider, 'model':response.model, 'is_external':True,
                     'request_hash':response.request_hash, 'response_hash':response.response_hash,
                     'request_id':response.request_id, 'usage':dict(response.usage)}}
            entries.append({'request':entry, 'attempt':attempt})
    calls = []
    verify = BackupManager.verify
    def counted(self, *args, **kwargs):
        calls.append(1)
        return verify(self, *args, **kwargs)
    loads = []
    loader = knowledge_module.load_knowledge_snapshot
    def counted_load(*args, **kwargs):
        loads.append(1)
        return loader(*args, **kwargs)
    monkeypatch.setattr(BackupManager, 'verify', counted)
    monkeypatch.setattr(knowledge_module, 'load_knowledge_snapshot', counted_load)
    if interruption == 'receipt':
        publish = tasks._publish_json
        def fail_receipt(path, value):
            if path.name == 'registry_committed.json':
                raise OSError('injected interruption')
            return publish(path, value)
        monkeypatch.setattr(tasks, '_publish_json', fail_receipt)
        result = tasks.run_configured_candidate_batch_task(cfg, path, claim_task_id='claim', candidates=entries, engine=engine)
        assert result['status'] == 'COMMITTED_RECEIPT_PENDING'
        monkeypatch.setattr(tasks, '_publish_json', publish)
    else:
        stage = BatchStagingManager.stage
        def interrupted(self, **kwargs):
            result = stage(self, **kwargs)
            if kwargs.get('batch_id') == tasks.candidate_batch_task_id('claim'):
                raise RuntimeError('injected prepared interruption')
            return result
        monkeypatch.setattr(BatchStagingManager, 'stage', interrupted)
        with pytest.raises(RuntimeError, match='prepared interruption'):
            tasks.run_configured_candidate_batch_task(cfg, path, claim_task_id='claim', candidates=entries, engine=engine)
        monkeypatch.setattr(BatchStagingManager, 'stage', stage)
    assert len(calls) == 1 and len(loads) == 2
    if interruption == 'prepared':
        queue_id = entries[0]['request']['item']['queue_id']
        with connect(path) as db:
            priority = db.execute('SELECT priority FROM translation_queue WHERE queue_id=?', (queue_id,)).fetchone()[0]
            db.execute("UPDATE translation_queue SET priority='HIGH' WHERE queue_id=?", (queue_id,))
        if priority != 'HIGH':
            with pytest.raises(StorageError, match='CANDIDATE_BATCH_PREPARED_BASELINE_CHANGED'):
                tasks.run_configured_candidate_batch_task(cfg, path, claim_task_id='claim', candidates=entries, engine=engine)
        with connect(path) as db:
            db.execute('UPDATE translation_queue SET priority=? WHERE queue_id=?', (priority, queue_id))
    resumed = tasks.run_configured_candidate_batch_task(cfg, path, claim_task_id='claim', candidates=entries, engine=engine)
    assert resumed['status'] == 'ALREADY_COMMITTED' and len(resumed['candidate_batch_results']) == 3
    assert resumed['queue_ids'] == [entry['request']['item']['queue_id'] for entry in entries]
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(path) as original, connect(Path(restored['target'])) as replayed:
        assert registry_state_fingerprint(original) == registry_state_fingerprint(replayed)
