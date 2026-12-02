from types import SimpleNamespace

import pytest

from action_tracker.operations.storage_v52_worker import configure_lifecycle
from action_tracker.operations.storage_v5_epoch import RecoveryError


def test_worker_keeps_lifecycle_disabled_by_default(tmp_path):
    assert configure_lifecycle(SimpleNamespace(scratch=tmp_path), {}, lambda *args: None) is None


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
