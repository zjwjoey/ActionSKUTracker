"""CI_SAFE: a released delta is accepted only from a covering snapshot."""
from datetime import date
import json

import pytest

from action_tracker.operations import registry_approval_batch as tasks
from action_tracker.operations.backup_restore import BackupRestoreManager
from action_tracker.operations.batch_recovery import BatchRecovery
from action_tracker.operations.batch_staging import BatchStagingManager, attachment_filename
from action_tracker.operations.registry_covered_task import read_covered_registry_task
from action_tracker.operations.storage_foundation import StorageError, read_database
from test_registry_ingest_checkpoint import setup_committed_ingest


def test_covered_delta_omission_requires_matching_backup_and_release_record(tmp_path):
    path, manager, cfg, source = setup_committed_ingest(tmp_path)
    tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
    previous = manager._paths(manager._current()[0])[1]
    manager.keep = 2
    manager.run(date(2026,8,31))
    covered = manager._paths(manager._current()[0])[1]
    staging = BatchStagingManager(manager.root / 'registry_tasks')
    batch = staging.read('ingest')
    payload = json.loads((batch.directory / 'payload.json').read_text(encoding='utf8'))
    delta = payload['delta']['sha256']
    marker = json.loads((batch.directory / 'registry_committed.json').read_text(encoding='utf8'))
    with read_database(covered, immutable=True) as db:
        assert read_covered_registry_task(db, staging, 'ingest') == batch
    release = {'format':'ACTION_REGISTRY_DELTA_RELEASE_V1', 'task_id':'ingest', 'marker':marker,
               'delta_sha256':delta, 'delta_name':attachment_filename(delta)}
    (batch.directory / 'registry_delta_release.json').write_text(json.dumps(release), encoding='utf8')
    (batch.directory / attachment_filename(delta)).unlink()
    with pytest.raises(StorageError, match='STORAGE_STAGED_BATCH_DAMAGED'):
        staging.read('ingest')
    with read_database(covered, immutable=True) as db:
        assert read_covered_registry_task(db, staging, 'ingest') == batch
        assert tasks.plan_approval_tasks(db, staging)['covered_sequence'] == 1
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
                             BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    assert recovery.restore_and_replay('candidate.sqlite3')['status'] == 'REPLAY_VERIFIED'
    with read_database(previous, immutable=True) as db:
        with pytest.raises(StorageError, match='REGISTRY_RELEASE_NOT_COVERED'):
            read_covered_registry_task(db, staging, 'ingest')
        with pytest.raises(StorageError, match='STORAGE_STAGED_BATCH_DAMAGED'):
            tasks.plan_approval_tasks(db, staging)
    qa = batch.directory / 'qa_evidence.json'
    original_qa = qa.read_bytes()
    qa.write_text('{"state":"tampered"}', encoding='utf8')
    with read_database(covered, immutable=True) as db:
        with pytest.raises(StorageError, match='REGISTRY_RELEASE_OTHER_EVIDENCE_CHANGED'):
            read_covered_registry_task(db, staging, 'ingest')
    qa.write_bytes(original_qa)
    release['delta_sha256'] = '0' * 64
    (batch.directory / 'registry_delta_release.json').write_text(json.dumps(release), encoding='utf8')
    with read_database(covered, immutable=True) as db:
        with pytest.raises(StorageError, match='REGISTRY_RELEASE_RECEIPT_INVALID'):
            read_covered_registry_task(db, staging, 'ingest')
