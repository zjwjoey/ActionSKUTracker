"""CI_SAFE: registry retention planning is read-only and dependency-aware."""
from datetime import date

import pytest

from action_tracker.database.connection import connect
from action_tracker.operations import registry_approval_batch as tasks
from action_tracker.operations.batch_staging import BatchStagingManager
from action_tracker.operations.registry_retention_plan import inspect_registry_retention
from action_tracker.operations.storage_foundation import StorageError
from test_registry_ingest_checkpoint import setup_committed_ingest


def test_covered_ingest_stays_protected_by_uncovered_claim(tmp_path):
    path, manager, cfg, source = setup_committed_ingest(tmp_path)
    tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
    manager.run(date(2026, 8, 31))
    claim = {'source_run_id':source['source_run_id'], 'source_commit_id':source['source_commit_id'],
             'ingest_task_id':'ingest', 'worker_id':'workflow-v2:fixture', 'limit':1}
    tasks.run_configured_claim_task(cfg, path, 'claim', claim)
    report = inspect_registry_retention(manager)
    rows = {row['task_id']:row for row in report['tasks']}
    assert report['status'] == 'REVIEW_ONLY' and report['deletion_authorized'] is False
    assert rows['ingest']['covered_by_all_backups'] and rows['ingest']['needed_by_uncovered_task']
    assert rows['claim']['dependencies'] == ['ingest'] and not rows['claim']['covered_by_all_backups']
    assert not any(row['future_review_candidate'] for row in rows.values())
    manager.run(date(2026, 9, 1))
    after = inspect_registry_retention(manager)
    assert all(row['covered_by_all_backups'] for row in after['tasks'])
    assert all(row['future_review_candidate'] for row in after['tasks'])
    assert after['deletion_authorized'] is False
    assert len(list(BatchStagingManager(manager.root / 'registry_tasks').inventory())) == 2


def test_unconfirmed_and_provider_attempts_prevent_future_release_review(tmp_path):
    path, manager, cfg, source = setup_committed_ingest(tmp_path)
    tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
    manager.run(date(2026, 8, 31))
    staging = BatchStagingManager(manager.root / 'registry_tasks')
    staging.stage(batch_id='unfinished', source_type='REGISTRY_APPROVAL_TASK', base_commit_id=source['source_commit_id'],
                  payload={'task_id':'unfinished', 'claim_request':{'ingest_task_id':'ingest'}},
                  qa_evidence={'state':'PASS'}, source_manifest={'test':'true'})
    attempt = manager.root / 'provider_attempts' / 'unknown'
    attempt.mkdir(parents=True)
    (attempt / 'intent.json').write_text('{}', encoding='utf8')
    report = inspect_registry_retention(manager)
    assert set(report['blockers']) == {'REGISTRY_TASK_UNCONFIRMED', 'PROVIDER_ATTEMPTS_REQUIRE_RECONCILIATION'}
    assert not any(row['future_review_candidate'] for row in report['tasks'])
    assert report['deletion_authorized'] is False


def test_all_retained_backups_must_cover_task(tmp_path):
    path, manager, cfg, source = setup_committed_ingest(tmp_path)
    manager.keep = 2
    tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
    manager.run(date(2026, 8, 31))
    report = inspect_registry_retention(manager)
    assert len(report['backup_coverage']) == 2
    assert sorted(x['covered_sequence'] for x in report['backup_coverage']) == [0, 1]
    assert not report['tasks'][0]['covered_by_all_backups']
    assert not report['tasks'][0]['future_review_candidate']
    assert report['deletion_authorized'] is False


def test_changed_primary_schema_blocks_review(tmp_path):
    path, manager, cfg, source = setup_committed_ingest(tmp_path)
    tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
    with connect(path) as db:
        db.execute('CREATE TABLE unrelated_new_schema (value TEXT)')
    with pytest.raises(StorageError, match='REGISTRY_RETENTION_DATABASE_MISMATCH'):
        inspect_registry_retention(manager)
