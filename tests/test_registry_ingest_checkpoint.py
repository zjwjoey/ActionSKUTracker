"""CI_SAFE: source and queue ingestion have durable transactional evidence."""
from datetime import date
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from action_tracker.database.connection import connect
from action_tracker.database.storage_ledger import initialize_storage_ledger
from action_tracker.operations import registry_approval_batch as tasks
from action_tracker.operations.backup_manager import BackupManager
from action_tracker.operations.backup_restore import BackupRestoreManager
from action_tracker.operations.batch_recovery import BatchRecovery
from action_tracker.operations.batch_staging import BatchStagingManager
from action_tracker.operations.registry_state_fingerprint import registry_state_fingerprint
from action_tracker.operations.storage_foundation import StorageError
from action_tracker.localization.registry.repository import LocalizationRegistry
from test_localization_correction_apply import _primary
from test_database_integration import _cfg, _bundle


def setup_ingest(tmp_path):
    path = _primary(tmp_path)
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        initialize_storage_ledger(db)
    manager = BackupManager(path, tmp_path / 'archive', reserve_bytes=0)
    manager.run(date(2026, 9, 8))
    request = {'source_ready':True, 'source_commit_id':'C1', 'source_run_id':'source-run',
               'observed_at':'2026-09-08', 'records':[{'sku':'1001', 'name_es':'Producto',
               'cat1_es':'Hogar', 'cat2_es':'Almacenamiento', 'spec_es':'2 unidades',
               'desc_es':'Descripción', 'details_es':'Detalles'}]}
    return path, manager, request


def setup_committed_ingest(tmp_path):
    from action_tracker.database.integration import commit_daily_bundle
    from action_tracker.operations.registry import committed_registry_records
    cfg = _cfg(tmp_path, mode='SQLITE_PRIMARY')
    path = cfg['storage']['db_path']
    head = commit_daily_bundle(cfg, _bundle(cfg, run_id='daily-source'))
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        initialize_storage_ledger(db)
    manager = BackupManager(path, tmp_path / 'archive', reserve_bytes=0)
    manager.run(date(2026, 8, 30))
    records = committed_registry_records(cfg, source_run_id='daily-source', fact_commit_id=head, business_date='2026-08-30')
    request = {'source_ready':True, 'source_commit_id':head, 'fact_commit_id':head,
               'source_run_id':'daily-source', 'observed_at':'2026-08-30', 'records':records}
    cfg['sqlite_backup_v1'] = {'enabled':True, 'source_db':str(path), 'archive_root':str(manager.root),
                                'exact_daily_replay':True, 'reserve_bytes':0}
    return path, manager, cfg, request


def test_ingest_task_restores_all_registry_tables(tmp_path):
    path, manager, request = setup_ingest(tmp_path)
    result = tasks.apply_approval_task(manager, 'ingest', [], actor='service:workflow-v2-source-ingest',
                                       ingest_request=request)
    assert result['status'] == 'COMMITTED'
    assert result['ingest_result']['source_versions'] == 1
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(path) as primary, connect(Path(restored['target'])) as candidate:
        assert registry_state_fingerprint(primary) == registry_state_fingerprint(candidate)
        assert candidate.execute("SELECT COUNT(*) FROM translation_queue WHERE run_id='source-run'").fetchone()[0] > 0


def test_changed_source_and_bad_head_are_rejected_before_write(tmp_path):
    path, manager, request = setup_ingest(tmp_path)
    with connect(path) as db:
        before = registry_state_fingerprint(db)
    bad = {**request, 'records':[{**request['records'][0], 'name_es':'incorrecto'}]}
    with pytest.raises(StorageError, match='SOURCE_CHANGED'):
        tasks.apply_approval_task(manager, 'bad-source', [], actor='service:workflow-v2-source-ingest', ingest_request=bad)
    with pytest.raises(StorageError, match='CONTEXT_INVALID'):
        tasks.apply_approval_task(manager, 'bad-head', [], actor='service:workflow-v2-source-ingest',
                                  ingest_request={**request, 'source_commit_id':'other'})
    with connect(path) as db:
        assert registry_state_fingerprint(db) == before


def test_ingest_receipt_interruption_resumes_without_repeating(tmp_path, monkeypatch):
    path, manager, cfg, request = setup_committed_ingest(tmp_path)
    publish = tasks._publish_json
    def fail_receipt(path, value):
        if path.name == 'registry_committed.json':
            raise OSError('injected interruption')
        return publish(path, value)
    monkeypatch.setattr(tasks, '_publish_json', fail_receipt)
    assert tasks.run_configured_ingest_task(cfg, path, 'ingest', request)['status'] == 'COMMITTED_RECEIPT_PENDING'
    with connect(path) as db:
        fingerprint = registry_state_fingerprint(db)
    monkeypatch.setattr(tasks, '_publish_json', publish)
    assert tasks.run_configured_ingest_task(cfg, path, 'ingest', request)['status'] == 'ALREADY_COMMITTED'
    with connect(path) as db:
        assert registry_state_fingerprint(db) == fingerprint
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(Path(restored['target'])) as candidate:
        assert registry_state_fingerprint(candidate) == fingerprint
    with pytest.raises(StorageError, match='RESUME_SCOPE_CHANGED'):
        tasks.run_configured_ingest_task(cfg, path, 'ingest', {**request, 'observed_at':'2026-09-09'})


def test_ingest_rejects_changed_or_incomplete_committed_scope(tmp_path):
    path, manager, cfg, request = setup_committed_ingest(tmp_path)
    with pytest.raises(StorageError, match='COMMITTED_BINDING_REQUIRED'):
        tasks.run_configured_ingest_task(cfg, path, 'unbound', {k:v for k,v in request.items() if k != 'fact_commit_id'})
    bad = {**request, 'records':[{**request['records'][0], 'name_es':'incorrecto'}]}
    with pytest.raises(StorageError, match='COMMITTED_SCOPE_MISMATCH'):
        tasks.run_configured_ingest_task(cfg, path, 'modified', bad)
    incomplete = {**request, 'records':[{k:v for k,v in request['records'][0].items() if k != 'spec_es'}]}
    with pytest.raises(StorageError, match='COMMITTED_SCOPE_MISMATCH'):
        tasks.run_configured_ingest_task(cfg, path, 'incomplete', incomplete)
    reduced = {**request, 'records':[{**request['records'][0], '_registry_allowed_fields':['name_es']}]}
    with pytest.raises(StorageError, match='COMMITTED_SCOPE_MISMATCH'):
        tasks.run_configured_ingest_task(cfg, path, 'reduced', reduced)
    with pytest.raises(StorageError, match='COMMITTED_SOURCE_MISSING'):
        tasks.run_configured_ingest_task(cfg, path, 'bad-fact', {**request, 'fact_commit_id':'other'})
    from action_tracker.database.production import ProductionDatabaseError
    with connect(path) as db:
        db.execute("UPDATE collection_quality_metrics SET metric_value='0' WHERE run_id='daily-source' AND metric_name='listing_unique'")
    with pytest.raises(ProductionDatabaseError, match='COLLECTION_QUALITY_HASH_MISMATCH'):
        tasks.run_configured_ingest_task(cfg, path, 'bad-qa', request)


def test_ingest_does_not_invent_missing_observation_fields(tmp_path):
    path, manager, request = setup_ingest(tmp_path)
    record = {key:value for key, value in request['records'][0].items() if key not in {'desc_es','details_es'}}
    tasks.apply_approval_task(manager, 'partial', [], actor='service:workflow-v2-source-ingest',
                              ingest_request={**request, 'records':[record]})
    with connect(path) as db:
        value = json.loads(db.execute("SELECT source_fields_json FROM translation_source_versions WHERE official_sku='1001'").fetchone()[0])
        assert value['desc_es'] is None and value['details_es'] is None


def test_workflow_ingest_uses_committed_checkpoint_and_retries(tmp_path, monkeypatch):
    from action_tracker.workflow_v2.runner import WorkflowV2Runner
    from action_tracker.localization import runtime_builder
    path, manager, cfg, request = setup_committed_ingest(tmp_path)
    runner = WorkflowV2Runner.__new__(WorkflowV2Runner)
    runner.production_primary = True
    runner.cfg = cfg
    runner.temp_db = path
    runner.context = SimpleNamespace(source_ready=True, source_commit_id=request['source_commit_id'],
                                     collection_run_id=request['source_run_id'], workflow_run_id='workflow',
                                     business_date=request['observed_at'])
    runner.records = request['records']
    runner.auto_translation = False
    runner.provider = None
    runner._runtime_cfg = lambda: cfg
    monkeypatch.setattr(runtime_builder, 'build_translation_runtime', lambda *a, **kw: SimpleNamespace())
    assert runner._registry_ingest().status == 'PASS'
    with connect(path) as db:
        before = registry_state_fingerprint(db)
    assert runner._registry_ingest().status == 'PASS'
    with connect(path) as db:
        assert registry_state_fingerprint(db) == before
    assert len(list(BatchStagingManager(manager.root / 'registry_tasks').inventory())) == 1
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(Path(restored['target'])) as candidate:
        assert registry_state_fingerprint(candidate) == before


def test_candidate_writes_can_share_one_rollback_transaction(tmp_path):
    path, manager, request = setup_ingest(tmp_path)
    tasks.apply_approval_task(manager, 'ingest', [], actor='service:workflow-v2-source-ingest', ingest_request=request)
    registry = LocalizationRegistry(path, role='PRIMARY')
    with connect(path) as db:
        initial = registry_state_fingerprint(db)
        db.execute('BEGIN IMMEDIATE')
        assert registry.claim_queue(limit=1, run_id='source-run', transaction=db)
        db.rollback()
        assert registry_state_fingerprint(db) == initial
    item = registry.claim_queue(limit=1, run_id='source-run')[0]
    with connect(path) as db:
        before = registry_state_fingerprint(db)
        db.execute('BEGIN IMMEDIATE')
        call = registry.record_provider_call(provider='fixture', model='fixture', request_hash='req',
            response_hash='resp', source_hash=item['source_hash'], status='COMPLETED', transaction=db)
        revision = registry.record_revision_for_sku(item['official_sku'], item['requested_fields'], '测试',
            source_hash=item['source_hash'], provider='fixture', repair_reason='TEST', qa_status='PASS',
            provider_call_id=call, transaction=db)
        registry.record_finding(revision, rule_id='TEST', severity='INFO', evidence={}, transaction=db)
        assert registry.complete_queue(item['queue_id'], transaction=db)
        db.rollback()
    with connect(path) as db:
        assert registry_state_fingerprint(db) == before
    registry.close()


def test_claim_is_bound_to_ingest_and_recovered_without_provider_call(tmp_path):
    path, manager, cfg, request = setup_committed_ingest(tmp_path)
    tasks.run_configured_ingest_task(cfg, path, 'ingest', request)
    claim = {'source_run_id':request['source_run_id'], 'source_commit_id':request['source_commit_id'],
             'ingest_task_id':'ingest', 'worker_id':'workflow-v2:fixture', 'limit':3}
    with pytest.raises(StorageError, match='INGEST_NOT_PROVEN'):
        tasks.apply_approval_task(manager, 'wrong-claim', [], actor='service:workflow-v2-queue-claim',
                                  claim_request={**claim, 'source_run_id':'other'})
    result = tasks.apply_approval_task(manager, 'claim', [], actor='service:workflow-v2-queue-claim',
                                       claim_request=claim)
    assert result['status'] == 'COMMITTED'
    assert result['claimed']
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(path) as primary, connect(Path(restored['target'])) as candidate:
        assert registry_state_fingerprint(primary) == registry_state_fingerprint(candidate)
        for item in result['claimed']:
            assert candidate.execute('SELECT status FROM translation_queue WHERE queue_id=?',
                                     (item['queue_id'],)).fetchone()[0] == 'CLAIMED'


def test_claim_receipt_interruption_reconciles_without_reclaim(tmp_path, monkeypatch):
    path, manager, cfg, request = setup_committed_ingest(tmp_path)
    tasks.run_configured_ingest_task(cfg, path, 'ingest', request)
    claim = {'source_run_id':request['source_run_id'], 'source_commit_id':request['source_commit_id'],
             'ingest_task_id':'ingest', 'worker_id':'workflow-v2:fixture', 'limit':1}
    publish = tasks._publish_json
    def fail_receipt(path, value):
        if path.name == 'registry_committed.json':
            raise OSError('injected interruption')
        return publish(path, value)
    monkeypatch.setattr(tasks, '_publish_json', fail_receipt)
    result = tasks.run_configured_claim_task(cfg, path, 'claim', claim)
    assert result['status'] == 'COMMITTED_RECEIPT_PENDING'
    with connect(path) as db:
        before = registry_state_fingerprint(db)
    monkeypatch.setattr(tasks, '_publish_json', publish)
    result_again = tasks.run_configured_claim_task(cfg, path, 'claim', claim)
    assert result_again['status'] == 'ALREADY_COMMITTED'
    assert result_again['claimed'] == result['claimed']
    with connect(path) as db:
        assert registry_state_fingerprint(db) == before
    with pytest.raises(StorageError, match='RESUME_SCOPE_CHANGED'):
        tasks.run_configured_claim_task(cfg, path, 'claim', {**claim, 'limit':2})


def test_claim_fails_closed_when_ingest_receipt_is_missing(tmp_path):
    path, manager, cfg, request = setup_committed_ingest(tmp_path)
    tasks.run_configured_ingest_task(cfg, path, 'ingest', request)
    staging = BatchStagingManager(manager.root / 'registry_tasks')
    (staging.read('ingest').directory / 'registry_committed.json').unlink()
    claim = {'source_run_id':request['source_run_id'], 'source_commit_id':request['source_commit_id'],
             'ingest_task_id':'ingest', 'worker_id':'workflow-v2:fixture', 'limit':1}
    with pytest.raises(StorageError, match='INGEST_EVIDENCE_MISSING'):
        tasks.run_configured_claim_task(cfg, path, 'claim', claim)
