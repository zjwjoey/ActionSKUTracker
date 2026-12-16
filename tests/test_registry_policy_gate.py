"""CI_SAFE: transactional policy rechecks cannot expand auto-approval."""
import pytest

from action_tracker.database.connection import connect
from action_tracker.localization.registry.repository import LocalizationRegistry
from action_tracker.operations.registry_policy_gate import validate_policy_decision
from action_tracker.operations.storage_foundation import StorageError
from test_registry_approval_batch import prepared
from action_tracker.operations.registry_approval_batch import apply_approval_task, run_configured_policy_task
from action_tracker.operations import registry_approval_batch as approval_module
from action_tracker.operations.batch_staging import BatchStagingManager
from action_tracker.operations.backup_restore import BackupRestoreManager
from action_tracker.operations.batch_recovery import BatchRecovery
from pathlib import Path
from types import SimpleNamespace


def test_prepared_policy_rechecks_gates_and_restores_without_duplicate_approval(tmp_path, monkeypatch):
    path, manager, _ = prepared(tmp_path)
    registry = LocalizationRegistry(path, role='PRIMARY')
    with connect(path) as db:
        unit = db.execute("SELECT unit_id FROM translation_units WHERE field_name='cat1_es'").fetchone()[0]
        source_hash = db.execute("SELECT source_hash FROM translation_source_versions WHERE official_sku='1001'").fetchone()[0]
    revision = registry.record_revision(unit_id=unit, target_text='家居', provider='fixture', model='fixture',
        request_hash='r', response_hash='s', source_hash=source_hash, qa_status='PASS', review_status='PENDING')
    registry.close()
    with connect(path) as db:
        db.execute("UPDATE translation_queue SET status='COMPLETED' WHERE requested_fields='cat1'")
        target_hash = db.execute('SELECT target_hash FROM translation_revisions WHERE revision_id=?', (revision,)).fetchone()[0]
    context = {'source_ready':True, 'auto_policy':True, 'source_commit_id':'C1', 'queue_run_id':'uncovered'}
    decision = {'revision_id':revision, 'sku':'1001', 'field':'cat1_es', 'unit_id':unit,
                'source_hash':source_hash, 'target_hash':target_hash, 'qa_status':'PASS',
                'canonical_qa_status':'NOT_REQUIRED', 'policy_id':'QWEN_AUTO_VALIDATE_V1',
                'policy_version':'QWEN_AUTO_VALIDATE_V1', 'decision':'AUTO_VALIDATED',
                'decision_id':revision + ':QWEN_AUTO_VALIDATE_V1'}
    cfg = {'sqlite_backup_v1':{'enabled':True, 'source_db':str(path), 'archive_root':str(manager.root),
                                'exact_daily_replay':True, 'reserve_bytes':0}}
    stage = BatchStagingManager.stage
    def interrupt(self, **kwargs):
        result = stage(self, **kwargs)
        if kwargs.get('batch_id') == 'policy-prepared':
            raise RuntimeError('prepared interruption')
        return result
    monkeypatch.setattr(BatchStagingManager, 'stage', interrupt)
    with pytest.raises(RuntimeError, match='prepared interruption'):
        run_configured_policy_task(cfg, path, 'policy-prepared', [decision], context=context)
    monkeypatch.setattr(BatchStagingManager, 'stage', stage)
    with connect(path) as db:
        original_priority = db.execute("SELECT priority FROM translation_queue WHERE requested_fields='cat1'").fetchone()[0]
        db.execute("UPDATE translation_queue SET priority='TEST_DRIFT' WHERE requested_fields='cat1'")
    with pytest.raises(StorageError, match='REGISTRY_POLICY_PREPARED_BASELINE_CHANGED'):
        run_configured_policy_task(cfg, path, 'policy-prepared', [decision], context=context)
    with connect(path) as db:
        db.execute("UPDATE translation_queue SET priority=? WHERE requested_fields='cat1'", (original_priority,))
        db.execute("UPDATE product_localizations SET spec='changed' WHERE official_sku='1001' AND language='es'")
    with pytest.raises(StorageError, match='REGISTRY_POLICY_OFFICIAL_SOURCE_CHANGED'):
        run_configured_policy_task(cfg, path, 'policy-prepared', [decision], context=context)
    with connect(path) as db:
        db.execute("UPDATE product_localizations SET spec='2 unidades' WHERE official_sku='1001' AND language='es'")
    publish = approval_module._publish_json
    def fail_receipt(path_, value):
        if path_.name == 'registry_committed.json':
            raise OSError('injected receipt loss')
        return publish(path_, value)
    monkeypatch.setattr(approval_module, '_publish_json', fail_receipt)
    outcome = run_configured_policy_task(cfg, path, 'policy-prepared', [decision], context=context)
    assert outcome['status'] == 'COMMITTED_RECEIPT_PENDING'
    monkeypatch.setattr(approval_module, '_publish_json', publish)
    assert approval_module.resume_prepared_policy(manager, 'policy-prepared')['status'] == 'ALREADY_COMMITTED'
    assert run_configured_policy_task(cfg, path, 'policy-prepared', [decision], context=context)['status'] == 'ALREADY_COMMITTED'
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(Path(restored['target'])) as db:
        assert db.execute('SELECT review_status FROM translation_revisions WHERE revision_id=?', (revision,)).fetchone()[0] == 'APPROVED'
        assert db.execute("SELECT COUNT(*) FROM translation_revision_events WHERE revision_id=? AND event_type='AUTO_VALIDATED'", (revision,)).fetchone()[0] == 1


def test_policy_gate_preserves_low_risk_source_and_qa_boundaries(tmp_path):
    path, _, name_revision = prepared(tmp_path)
    registry = LocalizationRegistry(path, role='PRIMARY')
    with connect(path) as db:
        unit = db.execute("SELECT unit_id FROM translation_units WHERE field_name='cat1_es'").fetchone()[0]
        source_hash = db.execute("SELECT source_hash FROM translation_source_versions WHERE official_sku='1001'").fetchone()[0]
    revision = registry.record_revision(unit_id=unit, target_text='家居', provider='fixture', model='fixture',
        request_hash='r', response_hash='s', source_hash=source_hash, qa_status='PASS', review_status='PENDING')
    registry.close()
    context = {'source_ready':True, 'auto_policy':True, 'source_commit_id':'C1', 'queue_run_id':'uncovered'}
    with connect(path) as db:
        db.execute("UPDATE translation_queue SET status='COMPLETED' WHERE requested_fields IN ('cat1','name')")
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        decision = {'revision_id':revision, 'sku':'1001', 'field':'cat1_es', 'unit_id':unit,
                    'source_hash':source_hash, 'qa_status':'PASS', 'canonical_qa_status':'NOT_REQUIRED',
                    'target_hash':db.execute('SELECT target_hash FROM translation_revisions WHERE revision_id=?', (revision,)).fetchone()[0],
                    'policy_id':'QWEN_AUTO_VALIDATE_V1', 'policy_version':'QWEN_AUTO_VALIDATE_V1',
                    'decision':'AUTO_VALIDATED'}
        assert validate_policy_decision(db, decision, context)['decision'] == 'AUTO_VALIDATED'
        name_unit = db.execute('SELECT unit_id FROM translation_revisions WHERE revision_id=?', (name_revision,)).fetchone()[0]
        name_hash = db.execute('SELECT target_hash FROM translation_revisions WHERE revision_id=?', (name_revision,)).fetchone()[0]
        with pytest.raises(StorageError, match='DECISION_CHANGED'):
            validate_policy_decision(db, {**decision,'revision_id':name_revision,'field':'name_es','unit_id':name_unit,'target_hash':name_hash}, context)
        with pytest.raises(StorageError, match='HEAD_CHANGED'):
            validate_policy_decision(db, decision, {**context,'source_commit_id':'other'})
        db.execute("UPDATE product_localizations SET spec='changed' WHERE official_sku='1001' AND language='es'")
        with pytest.raises(StorageError, match='OFFICIAL_SOURCE_CHANGED'):
            validate_policy_decision(db, decision, context)
        db.execute("UPDATE product_localizations SET spec='2 unidades' WHERE official_sku='1001' AND language='es'")
        db.execute("INSERT INTO translation_qa_findings(finding_id,revision_id,rule_id,severity,evidence_json,status,created_at) "
                   "VALUES('block',?,'RULE','HIGH','{}','OPEN','now')", (revision,))
        with pytest.raises(StorageError, match='QA_BLOCKED'):
            validate_policy_decision(db, decision, context)
        db.execute("DELETE FROM translation_qa_findings WHERE finding_id='block'")
        db.execute("UPDATE translation_queue SET status='PENDING' WHERE requested_fields='cat1'")
        with pytest.raises(StorageError, match='QUEUE_NOT_COMPLETED'):
            validate_policy_decision(db, decision, context)
        db.rollback()


def test_auto_policy_is_staged_and_recovered_as_one_task(tmp_path):
    path, manager, _ = prepared(tmp_path)
    registry = LocalizationRegistry(path, role='PRIMARY')
    with connect(path) as db:
        unit = db.execute("SELECT unit_id FROM translation_units WHERE field_name='cat1_es'").fetchone()[0]
        source_hash = db.execute("SELECT source_hash FROM translation_source_versions WHERE official_sku='1001'").fetchone()[0]
    revision = registry.record_revision(unit_id=unit, target_text='家居', provider='fixture', model='fixture',
        request_hash='r', response_hash='s', source_hash=source_hash, qa_status='PASS', review_status='PENDING')
    registry.close()
    with connect(path) as db:
        db.execute("UPDATE translation_queue SET status='COMPLETED' WHERE requested_fields='cat1'")
        target_hash = db.execute('SELECT target_hash FROM translation_revisions WHERE revision_id=?', (revision,)).fetchone()[0]
    context = {'source_ready':True, 'auto_policy':True, 'source_commit_id':'C1', 'queue_run_id':'uncovered'}
    decision = {'revision_id':revision, 'sku':'1001', 'field':'cat1_es', 'unit_id':unit,
                'source_hash':source_hash, 'target_hash':target_hash, 'qa_status':'PASS',
                'canonical_qa_status':'NOT_REQUIRED', 'policy_id':'QWEN_AUTO_VALIDATE_V1',
                'policy_version':'QWEN_AUTO_VALIDATE_V1', 'decision':'AUTO_VALIDATED',
                'decision_id':revision + ':QWEN_AUTO_VALIDATE_V1'}
    result = apply_approval_task(manager, 'policy-task', [revision], actor='human:workflow-v2-auto-policy',
                                 policy_decisions=[decision], policy_context=context)
    assert result['status'] == 'COMMITTED'
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(Path(restored['target'])) as db:
        assert db.execute('SELECT review_status FROM translation_revisions WHERE revision_id=?', (revision,)).fetchone()[0] == 'APPROVED'
        assert db.execute("SELECT COUNT(*) FROM translation_revision_events WHERE revision_id=? AND event_type='AUTO_VALIDATED'", (revision,)).fetchone()[0] == 1


def test_policy_resume_after_interrupted_receipt_does_not_repeat_approval(tmp_path, monkeypatch):
    path, manager, _ = prepared(tmp_path)
    registry = LocalizationRegistry(path, role='PRIMARY')
    with connect(path) as db:
        unit = db.execute("SELECT unit_id FROM translation_units WHERE field_name='cat1_es'").fetchone()[0]
        source_hash = db.execute("SELECT source_hash FROM translation_source_versions WHERE official_sku='1001'").fetchone()[0]
    revision = registry.record_revision(unit_id=unit, target_text='家居', provider='fixture', model='fixture',
        request_hash='r', response_hash='s', source_hash=source_hash, qa_status='PASS', review_status='PENDING')
    registry.close()
    with connect(path) as db:
        db.execute("UPDATE translation_queue SET status='COMPLETED' WHERE requested_fields='cat1'")
        target_hash = db.execute('SELECT target_hash FROM translation_revisions WHERE revision_id=?', (revision,)).fetchone()[0]
    context = {'source_ready':True, 'auto_policy':True, 'source_commit_id':'C1', 'queue_run_id':'uncovered'}
    decision = {'revision_id':revision, 'sku':'1001', 'field':'cat1_es', 'unit_id':unit,
                'source_hash':source_hash, 'target_hash':target_hash, 'qa_status':'PASS',
                'canonical_qa_status':'NOT_REQUIRED', 'policy_id':'QWEN_AUTO_VALIDATE_V1',
                'policy_version':'QWEN_AUTO_VALIDATE_V1', 'decision':'AUTO_VALIDATED',
                'decision_id':revision + ':QWEN_AUTO_VALIDATE_V1'}
    cfg = {'sqlite_backup_v1':{'enabled':True, 'source_db':str(path), 'archive_root':str(manager.root),
                                'exact_daily_replay':True, 'reserve_bytes':0}}
    publish = approval_module._publish_json
    def fail_receipt(path, value):
        if path.name == 'registry_committed.json':
            raise OSError('injected interruption')
        return publish(path, value)
    monkeypatch.setattr(approval_module, '_publish_json', fail_receipt)
    assert run_configured_policy_task(cfg, path, 'policy-resume', [decision], context=context)['status'] == 'COMMITTED_RECEIPT_PENDING'
    monkeypatch.setattr(approval_module, '_publish_json', publish)
    resumed = run_configured_policy_task(cfg, path, 'policy-resume', [{**decision,'decision':'HUMAN_APPROVED'}], context=context)
    assert resumed['status'] == 'ALREADY_COMMITTED'
    assert resumed['policy_decisions'][0]['decision'] == 'AUTO_VALIDATED'
    with connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM translation_revision_events WHERE revision_id=? AND event_type='AUTO_VALIDATED'", (revision,)).fetchone()[0] == 1
    with pytest.raises(StorageError, match='RESUME_SCOPE_CHANGED'):
        run_configured_policy_task(cfg, path, 'policy-resume', [{**decision,'target_hash':'changed'}], context=context)
    with pytest.raises(StorageError, match='RESUME_SCOPE_CHANGED'):
        run_configured_policy_task(cfg, path, 'policy-resume', [decision], context={**context,'source_commit_id':'other'})
    with connect(path) as db:
        db.execute("UPDATE product_localizations SET spec='changed' WHERE official_sku='1001' AND language='es'")
    with pytest.raises(StorageError, match='OFFICIAL_SOURCE_CHANGED'):
        run_configured_policy_task(cfg, path, 'policy-resume', [decision], context=context)


def test_workflow_policy_entry_uses_transactional_task_and_recovers(tmp_path):
    from action_tracker.workflow_v2.runner import WorkflowV2Runner
    path, manager, _ = prepared(tmp_path)
    registry = LocalizationRegistry(path, role='PRIMARY')
    with connect(path) as db:
        unit = db.execute("SELECT unit_id FROM translation_units WHERE field_name='cat1_es'").fetchone()[0]
        source_hash = db.execute("SELECT source_hash FROM translation_source_versions WHERE official_sku='1001'").fetchone()[0]
    revision = registry.record_revision(unit_id=unit, target_text='家居', provider='fixture', model='fixture',
        request_hash='r', response_hash='s', source_hash=source_hash, qa_status='PASS', review_status='PENDING')
    with connect(path) as db:
        db.execute("UPDATE translation_queue SET status='COMPLETED' WHERE requested_fields='cat1'")
    runner = WorkflowV2Runner.__new__(WorkflowV2Runner)
    runner.production_primary = True
    runner.temp_db = path
    runner.cfg = {'sqlite_backup_v1':{'enabled':True, 'source_db':str(path), 'archive_root':str(manager.root),
                                    'exact_daily_replay':True, 'reserve_bytes':0}}
    runner.context = SimpleNamespace(source_ready=True, source_commit_id='C1', collection_run_id='uncovered',
                                     workflow_run_id='fixture', translation_ready=False, review_required=False)
    runner.stages = {}
    runner.translation_results = [{'fixture':True}]
    runner.translation_runtime = SimpleNamespace(registry=registry)
    runner.auto_policy = True
    runner.allow_high_risk_auto_approval = False
    runner.directory = tmp_path / 'workflow'
    runner.directory.mkdir()
    assert runner._translation_policy().status == 'PASS'
    assert runner._translation_policy().status == 'PASS'
    with connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM translation_revision_events WHERE revision_id=? AND event_type='AUTO_VALIDATED'", (revision,)).fetchone()[0] == 1
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(Path(restored['target'])) as db:
        assert db.execute('SELECT review_status FROM translation_revisions WHERE revision_id=?', (revision,)).fetchone()[0] == 'APPROVED'
    registry.close()


def test_policy_review_can_be_reevaluated_after_human_approval(tmp_path):
    path, manager, revision = prepared(tmp_path)
    with connect(path) as db:
        db.execute("UPDATE translation_queue SET status='COMPLETED' WHERE requested_fields='name'")
        row = db.execute('''SELECT u.unit_id,r.source_hash,r.target_hash FROM translation_revisions r
                            JOIN translation_units u ON u.unit_id=r.unit_id WHERE r.revision_id=?''', (revision,)).fetchone()
    decision = {'revision_id':revision, 'sku':'1001', 'field':'name_es', 'unit_id':row[0],
                'source_hash':row[1], 'target_hash':row[2], 'qa_status':'PASS',
                'canonical_qa_status':'NOT_REQUIRED', 'policy_id':'QWEN_AUTO_VALIDATE_V1',
                'policy_version':'QWEN_AUTO_VALIDATE_V1', 'decision':'REVIEW_REQUIRED',
                'decision_id':revision + ':QWEN_AUTO_VALIDATE_V1'}
    context = {'source_ready':True, 'auto_policy':True, 'source_commit_id':'C1', 'queue_run_id':'uncovered'}
    cfg = {'sqlite_backup_v1':{'enabled':True, 'source_db':str(path), 'archive_root':str(manager.root),
                                'exact_daily_replay':True, 'reserve_bytes':0}}
    assert run_configured_policy_task(cfg, path, 'policy-review', [decision], context=context)['status'] == 'COMMITTED'
    registry = LocalizationRegistry(path, role='PRIMARY')
    assert registry.approve_revision(revision, actor='human:fixture')
    registry.close()
    human = {**decision, 'decision':'HUMAN_APPROVED'}
    assert run_configured_policy_task(cfg, path, 'policy-review', [human], context=context)['status'] == 'COMMITTED'
    assert run_configured_policy_task(cfg, path, 'policy-review', [human], context=context)['status'] == 'ALREADY_COMMITTED'
    with connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM translation_revision_events WHERE revision_id=? AND event_type='APPROVED'", (revision,)).fetchone()[0] == 1
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(Path(restored['target'])) as db:
        assert db.execute('SELECT review_status FROM translation_revisions WHERE revision_id=?', (revision,)).fetchone()[0] == 'APPROVED'


def test_production_exact_mode_blocks_unprotected_candidate_generation(tmp_path, monkeypatch):
    from action_tracker.operations import candidate_batch_worker
    from action_tracker.workflow_v2.contracts import StageResult, WorkflowContext
    from action_tracker.workflow_v2.runner import WorkflowV2Runner

    def forbidden(*args, **kwargs):
        pytest.fail("a candidate path ran without a durable ingest receipt")

    context = WorkflowContext(workflow_run_id="guard", business_date="2026-12-12",
        started_at="2026-12-12T00:00:00Z", source_ready=True,
        source_commit_id="fixture-commit", collection_run_id="fixture-daily")
    provider = SimpleNamespace(translate=forbidden)
    resolver = SimpleNamespace(provider=provider)
    worker = SimpleNamespace(resolver=resolver, process_once=forbidden)
    runner = WorkflowV2Runner(root=tmp_path, context=context, production_mode=True,
        auto_translation=True, provider=provider,
        cfg={"sqlite_backup_v1": {"exact_daily_replay": True}})
    runner.translation_runtime = SimpleNamespace(provider=provider, resolver=resolver, worker=worker)
    runner.translation_plan = [{"fixture": True}]
    runner.stages["REGISTRY_INGEST"] = StageResult("PASS")
    monkeypatch.setattr(runner, "_registry_ingest", lambda: StageResult("PASS"))
    monkeypatch.setattr(candidate_batch_worker, "process_claimed_provider_batch", forbidden)

    with pytest.raises(StorageError, match="WORKFLOW_TRANSLATION_INGEST_RECEIPT_REQUIRED"):
        runner._qwen_translate()
    assert not (runner.directory / "translation_claim.json").exists()
    assert not runner.temp_db.exists()
