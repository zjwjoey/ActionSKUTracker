"""CI_SAFE: staged ingestion and claim resume only from an exact baseline."""
from pathlib import Path

import pytest

from action_tracker.database.connection import connect
from action_tracker.operations import registry_approval_batch as tasks
from action_tracker.operations.backup_restore import BackupRestoreManager
from action_tracker.operations.batch_recovery import BatchRecovery
from action_tracker.operations.batch_staging import BatchStagingManager
from action_tracker.operations.registry_state_fingerprint import registry_state_fingerprint
from action_tracker.operations.storage_foundation import StorageError
from test_registry_ingest_checkpoint import setup_committed_ingest


@pytest.mark.parametrize('kind', ['ingest', 'claim'])
def test_prepared_task_resumes_only_unchanged_baseline_and_restores(tmp_path, monkeypatch, kind):
    path, manager, cfg, source = setup_committed_ingest(tmp_path)
    if kind == 'claim':
        tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
        request = {'source_run_id':source['source_run_id'], 'source_commit_id':source['source_commit_id'],
                   'ingest_task_id':'ingest', 'worker_id':'workflow-v2:fixture', 'limit':1}
        run = tasks.run_configured_claim_task
    else:
        request, run = source, tasks.run_configured_ingest_task
    task_id = 'prepared-' + kind
    stage = BatchStagingManager.stage
    def interrupt(self, **kwargs):
        batch = stage(self, **kwargs)
        if kwargs.get('batch_id') == task_id:
            raise RuntimeError('injected after staging')
        return batch
    monkeypatch.setattr(BatchStagingManager, 'stage', interrupt)
    with pytest.raises(RuntimeError, match='injected after staging'):
        run(cfg, path, task_id, request)
    monkeypatch.setattr(BatchStagingManager, 'stage', stage)
    with connect(path) as db:
        db.execute("INSERT INTO translation_memory_entries(tm_id,source_language,target_language,source_text,target_text,source_hash,created_at) VALUES('drift','es','zh','a','b','hash','2026-01-01')")
    with pytest.raises(StorageError, match='REGISTRY_PREPARED_BASELINE_CHANGED'):
        run(cfg, path, task_id, request)
    with connect(path) as db:
        db.execute("DELETE FROM translation_memory_entries WHERE tm_id='drift'")
    outcome = run(cfg, path, task_id, request)
    assert outcome['status'] == 'COMMITTED'
    assert run(cfg, path, task_id, request)['status'] == 'ALREADY_COMMITTED'
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(path) as original, connect(Path(restored['target'])) as replayed:
        assert registry_state_fingerprint(original) == registry_state_fingerprint(replayed)


@pytest.mark.parametrize('kind', ['ingest', 'claim'])
def test_resume_recovers_lost_receipt_and_competing_completion(tmp_path, monkeypatch, kind):
    path, manager, cfg, source = setup_committed_ingest(tmp_path)
    if kind == 'claim':
        tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
        request = {'source_run_id':source['source_run_id'], 'source_commit_id':source['source_commit_id'],
                   'ingest_task_id':'ingest', 'worker_id':'workflow-v2:fixture', 'limit':1}
        run = tasks.run_configured_claim_task
    else:
        request, run = source, tasks.run_configured_ingest_task
    task_id = 'prepared-' + kind
    stage = BatchStagingManager.stage
    def interrupt(self, **kwargs):
        result = stage(self, **kwargs)
        if kwargs.get('batch_id') == task_id:
            raise RuntimeError('prepared')
        return result
    monkeypatch.setattr(BatchStagingManager, 'stage', interrupt)
    with pytest.raises(RuntimeError, match='prepared'):
        run(cfg, path, task_id, request)
    monkeypatch.setattr(BatchStagingManager, 'stage', stage)
    publish = tasks._publish_json
    def fail_receipt(file, value):
        if file.name == 'registry_committed.json':
            raise OSError('receipt unavailable')
        return publish(file, value)
    monkeypatch.setattr(tasks, '_publish_json', fail_receipt)
    result = run(cfg, path, task_id, request)
    assert result['status'] == 'COMMITTED_RECEIPT_PENDING'
    monkeypatch.setattr(tasks, '_publish_json', publish)
    assert tasks.resume_prepared_ingest_or_claim(manager, task_id, expected_kind=kind)['status'] == 'ALREADY_COMMITTED'
    assert run(cfg, path, task_id, request)['status'] == 'ALREADY_COMMITTED'
