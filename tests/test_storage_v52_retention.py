import argparse
from copy import deepcopy
from types import SimpleNamespace

import pytest

from action_tracker.operations.backup_sets import read_json
from action_tracker.operations.storage_v5_cli import register
from action_tracker.operations.storage_v5_epoch import RecoveryError
from action_tracker.operations.storage_v52_retention import StorageRetentionCoordinator, issue_clearance


class Repository:
    config = SimpleNamespace(expected_repository_id="repository")

    def __init__(self):
        self.assets = {}
        for number in range(1, 5):
            sid = f"{number:032x}"
            self.assets[sid] = {"snapshot_id": sid, "backup_set_id": f"cycle-{number}",
                                "root_object_id": sid, "source_sha256": sid,
                                "incomplete": False, "logical_bytes": number, "file_count": 1,
                                "started_at": None, "finished_at": None, "pins": ["action-backup-retention"]}
        self.deleted = []

    def repository_status(self):
        return {"repository_id": self.config.expected_repository_id}

    def list_snapshots(self):
        return deepcopy(list(self.assets.values()))

    def verify_snapshot(self, sid):
        assert sid in self.assets
        return {"status": "SNAPSHOT_VERIFIED", "file_count": 1}

    def delete_verified_v52_recovery_snapshot(self, asset):
        sid = asset["snapshot_id"]
        assert self.assets[sid] == asset
        self.deleted.append(sid)
        del self.assets[sid]


@pytest.fixture
def retention(tmp_path, monkeypatch):
    epoch = SimpleNamespace(root=tmp_path, lock=tmp_path / "epoch.lock")
    backend = Repository()
    coordinator = StorageRetentionCoordinator(epoch, backend, daily=1, weekly=1, monthly=1)
    old = {"epoch_id": "old", "sequence": 1}
    current = {"epoch_id": "current", "sequence": 1}
    snapshots = sorted(backend.assets)
    inactive, prefix, active, index = snapshots

    def graph(repository, inventory, retired):
        assert repository == backend.config.expected_repository_id
        points = {
            "old:1": {"head": old, "business_time": "2025-01-01T00:00:00+00:00", "cycle_order": -1,
                      "paths": [] if retired.intersection((inactive, prefix)) else [
                          {"receipt": "old", "through": 1, "snapshots": [inactive, prefix]}]},
            "current:1": {"head": dict(current), "business_time": "2026-01-01T00:00:00+00:00", "cycle_order": 0,
                          "paths": [{"receipt": "current", "through": 1, "snapshots": [active]}]},
        }
        return dict(current), points, dict.fromkeys(snapshots[:3]), {}, set(), {index: "index-proof"}

    monkeypatch.setattr(coordinator, "_graph", graph)
    monkeypatch.setattr(coordinator, "_proofs", lambda *_: {})
    return coordinator, backend, current, snapshots


def test_preview_protects_index_and_recovery_point_then_retires(retention):
    coordinator, backend, _, snapshots = retention
    plan = coordinator.preview()
    assert plan["candidate_ids"] == snapshots[:2]
    assert plan["post_retire_unavailable_points"] == ["old:1"]
    assert plan["keep"][snapshots[-1]] == ["OPERATION_INDEX"]
    assert plan["estimated_reclaimable_physical_bytes"] is None
    clearance = issue_clearance(coordinator.epoch, plan["document_sha256"], "approved test")["clearance"]
    result = coordinator.retire(clearance)
    assert result["unavailable_points"] == ["old:1"]
    assert coordinator.retire(clearance) == result
    assert backend.deleted == snapshots[:2]
    assert coordinator.preview()["candidate_ids"] == []


@pytest.mark.parametrize("change", ["head", "pin", "unapproved-absence"])
def test_retirement_rechecks_inventory_and_head(retention, change):
    coordinator, backend, current, snapshots = retention
    plan = coordinator.preview()
    clearance = issue_clearance(coordinator.epoch, plan["document_sha256"], "approved test")["clearance"]
    if change == "head":
        current["tx_id"] = "new-head"
    elif change == "pin":
        backend.assets[snapshots[0]]["pins"].append("operator-protected")
    else:
        del backend.assets[snapshots[0]]
    with pytest.raises(RecoveryError, match="V52_RETIREMENT_PREVIEW_EXPIRED"):
        coordinator.retire(clearance)
    assert not backend.deleted


def test_deletion_recovers_after_receipt_write_interruption(retention):
    coordinator, backend, _, snapshots = retention
    plan = coordinator.preview()
    result = issue_clearance(coordinator.epoch, plan["document_sha256"], "approved test")

    def fail(stage):
        assert stage == "snapshot-deleted-before-receipt"
        raise RuntimeError("process interrupted")

    with pytest.raises(RuntimeError, match="process interrupted"):
        coordinator.retire(result["clearance"], failpoint=fail)
    assert backend.deleted == snapshots[:1]
    assert coordinator.retire(read_json(result["path"]))["retired_snapshot_ids"] == snapshots[:2]
    assert backend.deleted == snapshots[:2]


def test_manual_native_pin_cannot_be_cleared_by_retention(retention):
    coordinator, backend, _, snapshots = retention
    backend.assets[snapshots[0]]["pins"].append("operator-protected")
    plan = coordinator.preview()
    assert plan["candidate_ids"] == []
    assert plan["keep"][snapshots[0]] == ["NATIVE_HOLD", "NATIVE_HOLD_DEPENDENCY"]
    assert plan["keep"][snapshots[1]] == ["NATIVE_HOLD_DEPENDENCY"]


def test_repository_wide_cli_is_opt_in():
    parser = argparse.ArgumentParser()
    register(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["storage-v5", "--scope", "candidate", "retention-preview",
                              "--workspace", "work", "--repository-wide"])
    assert args.repository_wide



@pytest.mark.parametrize("permanent", [False, True])
def test_missing_recovery_dependency_is_blocked(permanent):
    with pytest.raises(RecoveryError, match="DEPENDENCY_MISSING_OR_UNVERIFIED"):
        StorageRetentionCoordinator._require_asset({}, set(), "missing", "v5-known", permanent=permanent)
    if permanent:
        with pytest.raises(RecoveryError, match="DEPENDENCY_MISSING_OR_UNVERIFIED"):
            StorageRetentionCoordinator._require_asset({}, {"missing"}, "missing", "v51-index", permanent=True)
