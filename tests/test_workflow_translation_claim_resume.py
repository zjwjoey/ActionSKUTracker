"""CI_SAFE: claimed work cannot disappear from a resumed workflow plan."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from action_tracker.database.connection import connect
from action_tracker.localization.engine import LocalizationEngine
from action_tracker.localization.knowledge import KnowledgeLoader
from action_tracker.localization.providers.base import FakeTranslationProvider
from action_tracker.localization.registry.repository import LocalizationRegistry
from action_tracker.localization.resolver import TranslationResolver
from action_tracker.localization.worker import TranslationQueueWorker
from action_tracker.operations import registry_approval_batch as tasks
from action_tracker.operations.backup_restore import BackupRestoreManager
from action_tracker.operations.batch_recovery import BatchRecovery
from action_tracker.operations.batch_staging import BatchStagingManager
from action_tracker.operations.registry_state_fingerprint import registry_state_fingerprint
from action_tracker.operations.storage_foundation import StorageError
from action_tracker.workflow_v2 import runner as workflow
from action_tracker.workflow_v2.contracts import StageResult
from action_tracker.workflow_v2.runner import WorkflowV2Runner
from test_candidate_batch_worker import three_item_claim
from test_registry_ingest_checkpoint import setup_committed_ingest


def test_resume_replans_claimed_work_and_does_not_report_false_completion(tmp_path):
    path, _, cfg, source = setup_committed_ingest(tmp_path)
    tasks.run_configured_ingest_task(cfg, path, 'ingest', source)
    claim = {'source_run_id':source['source_run_id'], 'source_commit_id':source['source_commit_id'],
             'ingest_task_id':'ingest', 'worker_id':'workflow-v2:fixture', 'limit':1}
    item = tasks.run_configured_claim_task(cfg, path, 'claim', claim)['claimed'][0]
    with connect(path) as db:
        db.execute("UPDATE translation_queue SET status='BLOCKED' WHERE run_id=? AND queue_id<>?", (source['source_run_id'], item['queue_id']))
    registry = LocalizationRegistry(path, role='PRIMARY')
    provider = FakeTranslationProvider(mapping={'name':'商品'})
    resolver = TranslationResolver(db_path=path, registry=registry, provider=provider)
    worker = TranslationQueueWorker(registry, resolver)
    runner = WorkflowV2Runner.__new__(WorkflowV2Runner)
    runner.temp_db, runner.directory, runner.production_primary = path, tmp_path / 'workflow', True
    runner.context = SimpleNamespace(collection_run_id=source['source_run_id'], workflow_run_id='fixture',
        source_ready=True, source_commit_id=source['source_commit_id'], translation_ready=True,
        translation_pending=False, export_ready=True, export_pending=False)
    runner.cfg, runner.auto_translation, runner.provider = cfg, True, provider
    runner.translation_runtime = SimpleNamespace(registry=registry, resolver=resolver, worker=worker, provider=provider)
    runner.translation_plan, runner.translation_results, runner.report = [], [], {}
    runner.stages = {'FACT_COMMIT':StageResult('PASS'), 'TRANSLATION_PLAN':StageResult('PASS'),
                     'QWEN_TRANSLATE':StageResult('PASS'), 'TRANSLATION_QA':StageResult('PASS')}
    runner._prepare_translation_resume_recovery()
    assert 'FACT_COMMIT' in runner.stages and 'TRANSLATION_PLAN' not in runner.stages
    assert runner.report['translation_resume_recovery']['statuses'] == ['CLAIMED']
    assert runner.report['translation_resume_recovery']['reason'] == 'RUN_SCOPED_INCOMPLETE_TRANSLATION_WORK'
    assert runner._translation_plan().details['queued'] == 1
    assert runner.translation_plan[0]['sku'] == item['official_sku']
    runner.stages['REGISTRY_INGEST'] = StageResult('PASS', {'ingest_task_id':'ingest'})
    with pytest.raises(StorageError, match='REGISTRY_CLAIM_EXISTING_WORK_REQUIRES_RECEIPT'):
        runner._qwen_translate()
    # Legacy path must report pending while the claim is live, not PASS.
    runner.cfg = {**cfg, 'sqlite_backup_v1':{'exact_daily_replay':False}}
    result = runner._qwen_translate()
    assert result.status == 'PENDING' and result.details['remaining'] == 1
    with connect(path) as db:
        assert db.execute('SELECT status FROM translation_queue WHERE queue_id=?', (item['queue_id'],)).fetchone()[0] == 'CLAIMED'
    resolver.close()



def test_workflow_resumes_committed_candidates_and_runs_next_bounded_batch(tmp_path, monkeypatch):
    cfg, path, manager, source = three_item_claim(tmp_path, preclaim=False)
    cfg["workflow_v2"] = {"translation_batch_limit": 1}

    class CountingProvider(FakeTranslationProvider):
        def __init__(self):
            super().__init__(mapping={"name": "商品"}, provider="qwen_mt", model="fixture")
            self.calls = []

        def translate(self, request):
            self.calls.append(request.sku)
            return super().translate(request)

    provider = CountingProvider()
    registry = LocalizationRegistry(path, role="PRIMARY")
    dictionary = tmp_path / "dictionary"
    dictionary.mkdir()
    cfg["paths"]["dictionary"] = str(dictionary)
    engine = LocalizationEngine(knowledge=KnowledgeLoader(dictionary).load())
    resolver = TranslationResolver(db_path=path, registry=registry, provider=provider, engine=engine)
    runner = WorkflowV2Runner.__new__(WorkflowV2Runner)
    runner.temp_db, runner.directory, runner.production_primary = path, tmp_path / "workflow", True
    runner.context = SimpleNamespace(collection_run_id=source["source_run_id"], workflow_run_id="recovery-test",
        source_ready=True, source_commit_id=source["source_commit_id"])
    runner.cfg, runner.auto_translation, runner.provider = cfg, True, provider
    runner.translation_runtime = SimpleNamespace(registry=registry, resolver=resolver,
        worker=TranslationQueueWorker(registry, resolver), provider=provider)
    runner.stages = {"REGISTRY_INGEST": StageResult("PASS", {"ingest_task_id": "ingest"})}

    assert runner._translation_plan().details["queued"] == 3
    publish = workflow._write_json

    def interrupt_result(path, value):
        if path.name == "translation_result.json":
            raise OSError("interrupted after candidates committed")
        publish(path, value)

    monkeypatch.setattr(workflow, "_write_json", interrupt_result)
    with pytest.raises(OSError, match="interrupted after candidates committed"):
        runner._qwen_translate()
    assert len(provider.calls) == 1
    mark = runner.directory / "translation_claim.json"
    assert json.loads(mark.read_text(encoding="utf-8"))["finished"] is False

    monkeypatch.setattr(workflow, "_write_json", publish)
    assert runner._translation_plan().details["queued"] == 2
    resumed = runner._qwen_translate()
    assert resumed.details["remaining"] == 2
    assert resumed.details["provider_calls"] == 0
    assert len(provider.calls) == 1

    continued = runner._qwen_translate()
    assert continued.details["remaining"] == 1
    assert continued.details["provider_calls"] == 1
    assert len(provider.calls) == 2
    assert runner._translation_plan().details["queued"] == 1
    assert runner._qwen_translate().status == "PASS"
    assert len(set(provider.calls)) == 3
    assert runner._translation_plan().details["queued"] == 0
    assert runner._qwen_translate().status == "PASS"
    assert len(provider.calls) == 3

    restored = BatchRecovery(BackupRestoreManager(manager, tmp_path / "restore"),
        BatchStagingManager(manager.root / "batches"), experimental_daily_replay=True).restore_and_replay("target.sqlite3")
    with connect(path) as original, connect(Path(restored["target"])) as replayed:
        assert registry_state_fingerprint(original) == registry_state_fingerprint(replayed)
    resolver.close()



def test_exact_translation_worker_requires_managed_workflow(monkeypatch, tmp_path, capsys):
    from action_tracker import cli, config, log
    from action_tracker.localization import runtime_builder

    cfg = {"paths": {"logs": tmp_path}, "sqlite_backup_v1": {"exact_daily_replay": True}}
    monkeypatch.delenv("ACTION_TRACKER_CONFIG_PROFILE", raising=False)
    monkeypatch.setattr(config, "load_settings", lambda: cfg)
    monkeypatch.setattr(config, "ensure_runtime_dirs", lambda cfg: None)
    monkeypatch.setattr(log, "setup_logging", lambda path: None)
    monkeypatch.setattr(runtime_builder, "build_translation_runtime",
                        lambda *args, **kwargs: pytest.fail("legacy worker runtime ran"))
    assert cli.main(["translation-worker", "--provider"]) == 2
    assert "EXACT_DAILY_REPLAY_REQUIRES_WORKFLOW_V2_TRANSLATION" in capsys.readouterr().err


def test_exact_workflow_backup_requires_managed_receipt(tmp_path):
    runner = WorkflowV2Runner.__new__(WorkflowV2Runner)
    runner.production_primary = True
    runner.cfg = {"sqlite_backup_v1": {"exact_daily_replay": True, "enabled": False}}
    runner.root = tmp_path
    runner.temp_db = tmp_path / "must-not-open.sqlite3"
    runner.context = SimpleNamespace(business_date="2026-12-12", workflow_run_id="no-managed-backup")
    result = runner._backup()
    assert result.status == "BLOCKED"
    assert result.details["error"] == "EXACT_DAILY_REPLAY_REQUIRES_MANAGED_BACKUP"
    assert not list(tmp_path.iterdir())
