from types import SimpleNamespace
from dataclasses import replace
from threading import Event

import pytest

from action_tracker.operations.storage_lifecycle import create_candidate
from action_tracker.operations.backup_sets import read_json, validate_seal, write_immutable
from action_tracker.operations.storage_v51_worker import SERVICE_STATE, configured_coordinator, serve_archive_worker
from action_tracker.operations.storage_v52_worker import configure_lifecycle
from action_tracker.operations.storage_v5_capacity import Budget, CapacityExceeded
from action_tracker.operations.storage_v5_cli import backend_config
from action_tracker.operations.storage_v5_epoch import Epoch, RecoveryError, epoch_lock
from action_tracker.operations.storage_v5_external_archive import configured_external_archive


def test_external_repository_requires_owned_pair_and_separate_capacity(tmp_path):
    local = tmp_path / "local"
    remote = tmp_path / "remote"
    create_candidate(local, protected_roots=[])
    marker = create_candidate(remote, protected_roots=[])
    workspace = local / "tasks"
    repository = remote / "repository"
    workspace.mkdir()
    repository.mkdir()
    epoch = Epoch(local, workspace, budget=Budget(local))
    executable = tmp_path / "kopia.exe"
    executable.touch()
    archive = {"enabled": True, "repository": str(repository), "repository_id": "a" * 64,
               "external_scope": str(remote), "external_limit_bytes": 12_000_000_000,
               "external_owner_token": marker["owner_token"], "kopia_executable": str(executable)}
    pair = configured_external_archive(epoch, archive, repository)
    args = SimpleNamespace(repository=repository, repository_id=archive["repository_id"],
                           kopia_executable=executable, timeout_seconds=5)
    with pytest.raises(RecoveryError, match="OUTSIDE_CAPACITY_SCOPE"):
        backend_config(args, local)
    config = backend_config(args, local, external_archive=pair)
    assert config.repository_path == str(repository)
    with pytest.raises(RecoveryError, match="BINDING_MISMATCH"):
        pair.verify(local, repository, "b" * 64)
    with pytest.raises(RecoveryError, match="BINDING_MISMATCH"):
        configured_external_archive(epoch, {**archive, "external_owner_token": "wrong"}, repository)
    with pytest.raises(RecoveryError, match="WRITES_ONLY_PROFILE"):
        configured_coordinator(epoch, {"archive": archive, "maintenance": {"enabled": True}})
    assert configured_coordinator(epoch, {"archive": archive}) is not None

    original_checks = []
    original = lambda: original_checks.append("called")
    backend = SimpleNamespace(config=config, snapshot_capacity_probe=original)
    with pytest.raises(CapacityExceeded):
        with replace(pair, limit_bytes=1024).admit_snapshot(backend, 16, 1024**2):
            pytest.fail("Accepted an upload without archive headroom")
    with pair.admit_snapshot(backend, 16, 1024**2):
        backend.snapshot_capacity_probe()
    assert backend.snapshot_capacity_probe is original
    assert len(original_checks) == 2


def test_worker_keeps_lifecycle_disabled_by_default(tmp_path):
    assert configure_lifecycle(SimpleNamespace(scratch=tmp_path), {}, lambda *args: None) is None


def test_archive_service_keeps_single_supervisor_and_recovers_after_a_busy_tick(tmp_path):
    stop = Event()
    calls = []

    def tick(*, force):
        calls.append(force)
        if len(calls) == 1:
            raise RecoveryError("RECOVERY_WRITER_ACTIVE")
        with pytest.raises(RecoveryError, match="RECOVERY_WRITER_ACTIVE"):
            with epoch_lock(tmp_path / "archive-service.lock"):
                pytest.fail("Two supervisors acquired the same service lock")
        stop.set()
        return {"state": "ARCHIVED", "last_archived_sequence": 3}

    coordinator = SimpleNamespace(epoch=SimpleNamespace(root=tmp_path), tick=tick)
    result = serve_archive_worker(coordinator, poll_seconds=1, stop=stop)
    assert calls == [True, True]
    assert result["phase"] == "STOPPED"
    assert result["outcome"] == {"state": "ARCHIVED", "last_archived_sequence": 3}
    assert validate_seal(read_json(tmp_path / "archive-service.json"), SERVICE_STATE) == result


def test_archive_service_reports_fatal_failure_and_releases_supervisor_lock(tmp_path):
    def tick(**_):
        raise RecoveryError("ARCHIVE_BINDING_CHANGED")

    coordinator = SimpleNamespace(epoch=SimpleNamespace(root=tmp_path), tick=tick)
    with pytest.raises(RecoveryError, match="BINDING_CHANGED"):
        serve_archive_worker(coordinator, poll_seconds=1)
    health = validate_seal(read_json(tmp_path / "archive-service.json"), SERVICE_STATE)
    assert health["phase"] == "FAILED" and health["error_type"] == "RecoveryError"
    with epoch_lock(tmp_path / "archive-service.lock"):
        assert health["outcome"] is None


def test_archive_service_drains_active_call_and_ignores_previous_instance_stop(tmp_path):
    health_file = tmp_path / "archive-service.json"
    stop_file = tmp_path / "archive-service-stop.json"
    write_immutable(stop_file, {"contract": SERVICE_STATE, "stop_instance": "previous-worker"})
    calls = []

    def tick(*, force):
        calls.append(force)
        instance = read_json(health_file)["instance"]
        staged = tmp_path / "staged-stop.json"
        write_immutable(staged, {"contract": SERVICE_STATE, "stop_instance": instance})
        staged.replace(stop_file)
        return {"state": "ARCHIVED", "last_archived_sequence": 7}

    clock = SimpleNamespace(is_set=lambda: False, wait=lambda _: False)
    coordinator = SimpleNamespace(epoch=SimpleNamespace(root=tmp_path), tick=tick)
    stopped = serve_archive_worker(coordinator, poll_seconds=1, stop=clock)
    assert calls == [True]
    assert stopped["phase"] == "STOPPED"
    assert stopped["outcome"]["last_archived_sequence"] == 7


@pytest.mark.parametrize("section, setting", [
    ("retention", "preserve_operation_index"),
    ("retention", "preserve_schema_boundaries"),
    ("retention", "require_clearance"),
    ("maintenance", "require_verified_retention"),
    ("maintenance", "require_capacity_admission"),
])
def test_worker_cannot_disable_lifecycle_protections(tmp_path, section, setting):
    profile = {"mode": "isolated-candidate", "retention": {"enabled": True}, "maintenance": {}}
    profile[section][setting] = False
    with pytest.raises(RecoveryError, match="PROTECTIONS_REQUIRED"):
        configure_lifecycle(SimpleNamespace(scratch=tmp_path), profile, lambda *args: None)


def test_worker_resumes_approved_retirement_before_preview(tmp_path):
    workspace = tmp_path / "work"
    interrupted = workspace / "retention-v52" / ("a" * 64)
    interrupted.mkdir(parents=True)
    (interrupted / "intent-001.json").touch()
    epoch = SimpleNamespace(root=workspace, scratch=tmp_path)
    actions = []

    def execute(action, selected, **kwargs):
        assert selected is epoch
        actions.append(action)
        if action == "retention-preview":
            return {"document_sha256": "b" * 64, "blockers": [], "counts": {}, "candidate_ids": []}
        assert kwargs["clearance"] == interrupted / "clearance.json"

    profile = {"mode": "isolated-candidate", "retention": {"enabled": True, "auto_retire": True}}
    tick = configure_lifecycle(epoch, profile, execute)
    assert tick(epoch)["state"] == "PREVIEWED"
    assert actions == ["retire", "retention-preview"]
