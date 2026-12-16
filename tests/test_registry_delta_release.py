"""CI_SAFE: isolated release of fully backed-up registry leaf deltas."""
from datetime import date
from pathlib import Path

import pytest

from action_tracker.database.connection import connect
from action_tracker.localization.engine import LocalizationEngine
from action_tracker.localization.knowledge import KnowledgeLoader
from action_tracker.localization.providers.base import FakeTranslationProvider, ProviderError
from action_tracker.localization.registry.repository import LocalizationRegistry
from action_tracker.localization.resolver import TranslationResolver
from action_tracker.localization.worker import TranslationQueueWorker
from action_tracker.operations import registry_approval_batch as tasks
from action_tracker.operations.backup_restore import BackupRestoreManager
from action_tracker.operations.batch_recovery import BatchRecovery
from action_tracker.operations.batch_staging import BatchStagingManager
from action_tracker.operations.candidate_batch_worker import process_claimed_provider_batch
from action_tracker.operations.registry_delta_release import release_covered_leaf_delta
from action_tracker.operations.registry_state_fingerprint import registry_state_fingerprint
from action_tracker.operations.registry_retention_plan import inspect_registry_retention
from action_tracker.operations.storage_foundation import StorageError
from test_candidate_batch_worker import three_item_claim


def setup_leaf(tmp_path, *, mixed=False):
    cfg, path, manager, claim = three_item_claim(tmp_path, seed_local=True, mixed=mixed)
    engine = LocalizationEngine(knowledge=KnowledgeLoader(cfg['paths']['dictionary']).load())
    registry = LocalizationRegistry(path, role='PRIMARY')
    resolver = TranslationResolver(db_path=path, registry=registry, engine=engine,
                                   provider=FakeTranslationProvider(mapping={'name':'商品'}, provider='qwen_mt', model='fixture'))
    worker = TranslationQueueWorker(registry, resolver)
    assert process_claimed_provider_batch(cfg, path, claim_task_id='claim', claim=claim, worker=worker).completed == 3
    return cfg, path, manager, claim, worker, resolver


def test_release_requires_coverage_and_remains_recoverable_and_idempotent(tmp_path):
    cfg, path, manager, claim, worker, resolver = setup_leaf(tmp_path)
    task_id = tasks.candidate_batch_task_id('claim')
    with pytest.raises(StorageError, match='REGISTRY_RELEASE_BACKUP_NOT_CAUGHT_UP'):
        release_covered_leaf_delta(manager, task_id)
    manager.run(date(2026,8,31))
    first = release_covered_leaf_delta(manager, task_id)
    assert first['status'] == 'COVERED_LEAF_DELTA_RELEASED'
    assert release_covered_leaf_delta(manager, task_id)['delta_sha256'] == first['delta_sha256']
    rows = {row['task_id']:row for row in inspect_registry_retention(manager)['tasks']}
    assert rows[task_id]['delta_already_released'] and not rows[task_id]['future_review_candidate']
    assert process_claimed_provider_batch(cfg, path, claim_task_id='claim', claim=claim, worker=worker).completed == 3
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(path) as original, connect(Path(restored['target'])) as replayed:
        assert registry_state_fingerprint(original) == registry_state_fingerprint(replayed)
    resolver.close()


def test_interruption_after_receipt_can_resume(tmp_path, monkeypatch):
    _, _, manager, _, _, resolver = setup_leaf(tmp_path)
    manager.run(date(2026,8,31))
    task_id = tasks.candidate_batch_task_id('claim')
    unlink = Path.unlink
    def interrupted(path, *args, **kwargs):
        if path.name.startswith('attachment-'):
            raise OSError('injected before delete')
        return unlink(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'unlink', interrupted)
    with pytest.raises(OSError, match='injected before delete'):
        release_covered_leaf_delta(manager, task_id)
    monkeypatch.setattr(Path, 'unlink', unlink)
    assert release_covered_leaf_delta(manager, task_id)['status'] == 'COVERED_LEAF_DELTA_RELEASED'
    resolver.close()


def test_retained_old_backup_blocks_release(tmp_path):
    _, _, manager, _, _, resolver = setup_leaf(tmp_path)
    manager.keep = 2
    manager.run(date(2026,8,31))
    with pytest.raises(StorageError, match='REGISTRY_RELEASE_BACKUP_NOT_CAUGHT_UP'):
        release_covered_leaf_delta(manager, tasks.candidate_batch_task_id('claim'))
    resolver.close()


def test_interruption_after_delta_removal_can_resume(tmp_path, monkeypatch):
    from action_tracker.operations import registry_delta_release as release_module
    _, _, manager, _, _, resolver = setup_leaf(tmp_path)
    manager.run(date(2026,8,31))
    task_id = tasks.candidate_batch_task_id('claim')
    sync = release_module._sync_directory
    def interrupted(directory):
        raise OSError('injected after delete')
    monkeypatch.setattr(release_module, '_sync_directory', interrupted)
    with pytest.raises(OSError, match='injected after delete'):
        release_covered_leaf_delta(manager, task_id)
    monkeypatch.setattr(release_module, '_sync_directory', sync)
    assert release_covered_leaf_delta(manager, task_id)['status'] == 'COVERED_LEAF_DELTA_RELEASED'
    resolver.close()


def test_active_claim_and_non_leaf_task_are_not_released(tmp_path):
    _, path, manager, _, _, resolver = setup_leaf(tmp_path)
    manager.run(date(2026,8,31))
    with pytest.raises(StorageError, match='REGISTRY_RELEASE_LEAF_REQUIRED'):
        release_covered_leaf_delta(manager, 'ingest')
    with connect(path) as db:
        db.execute("UPDATE translation_queue SET status='CLAIMED' WHERE queue_id=(SELECT queue_id FROM translation_queue LIMIT 1)")
    with pytest.raises(StorageError, match='REGISTRY_RELEASE_ACTIVE_CLAIM'):
        release_covered_leaf_delta(manager, tasks.candidate_batch_task_id('claim'))
    resolver.close()


def test_released_mixed_provider_batch_keeps_source_evidence(tmp_path):
    cfg, path, manager, claim, worker, resolver = setup_leaf(tmp_path, mixed=True)
    manager.run(date(2026,8,31))
    task_id = tasks.candidate_batch_task_id('claim')
    assert release_covered_leaf_delta(manager, task_id)['status'] == 'COVERED_LEAF_DELTA_RELEASED'
    assert process_claimed_provider_batch(cfg, path, claim_task_id='claim', claim=claim, worker=worker).completed == 3
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(path) as original, connect(Path(restored['target'])) as replayed:
        assert registry_state_fingerprint(original) == registry_state_fingerprint(replayed)
    resolver.close()


def test_released_terminal_outcome_is_idempotent_and_recoverable(tmp_path):
    cfg, path, manager, claim = three_item_claim(tmp_path, seed_local=True, mixed=True)
    engine = LocalizationEngine(knowledge=KnowledgeLoader(cfg['paths']['dictionary']).load())
    class TerminalProvider(FakeTranslationProvider):
        def translate(self, request):
            raise ProviderError('BAD_REQUEST', 'invalid', retryable=False,
                                provider='qwen_mt', model='fixture', request_hash='req')
    registry = LocalizationRegistry(path, role='PRIMARY')
    resolver = TranslationResolver(db_path=path, registry=registry, engine=engine,
                                   provider=TerminalProvider(provider='qwen_mt', model='fixture'))
    worker = TranslationQueueWorker(registry, resolver)
    result = process_claimed_provider_batch(cfg, path, claim_task_id='claim', claim=claim, worker=worker)
    assert (result.completed, result.failed) == (2, 1)
    with connect(path) as db:
        queue_id = db.execute("SELECT queue_id FROM translation_queue WHERE official_sku='1003'").fetchone()[0]
    manager.run(date(2026,8,31))
    task_id = tasks.outcome_task_id('claim', queue_id)
    assert release_covered_leaf_delta(manager, task_id)['status'] == 'COVERED_LEAF_DELTA_RELEASED'
    again = process_claimed_provider_batch(cfg, path, claim_task_id='claim', claim=claim, worker=worker)
    assert (again.completed, again.failed) == (2, 1)
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
        BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(path) as original, connect(Path(restored['target'])) as replayed:
        assert registry_state_fingerprint(original) == registry_state_fingerprint(replayed)
    resolver.close()
