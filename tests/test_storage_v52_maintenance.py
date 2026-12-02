import subprocess
import sys
from types import SimpleNamespace

import pytest

from action_tracker.operations import storage_v52_maintenance as maintenance
from action_tracker.operations import storage_v5_cli
from action_tracker.operations.storage_v5_capacity import Budget, CapacityExceeded
from action_tracker.operations.storage_v5_epoch import RecoveryError


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    epoch = SimpleNamespace(root=tmp_path / "task-fixture", scratch=tmp_path, budget=Budget(tmp_path))
    epoch.root.mkdir()
    (tmp_path / "repository").mkdir()
    (tmp_path / "cache").mkdir()
    head = {"epoch_id": "active", "sequence": 7}
    status = {"state": "CURRENT", "unarchived_transactions": 0, "last_archived_sequence": 7,
              "database_head": head}
    monkeypatch.setattr(storage_v5_cli, "inspect_epoch", lambda _: status)
    monkeypatch.setattr(maintenance, "pending_prefix_sequences", lambda _: [])
    item = {"incomplete": False, "root_object_id": "stable"}
    plan = {"blockers": [], "candidate_ids": [], "active_head": head, "repository_id": "isolated",
            "snapshot_inventory": {"test-snapshot": item}, "document_sha256": "plan"}
    backend = SimpleNamespace(config=SimpleNamespace(repository_path=str(tmp_path / "repository")),
                              workspace=tmp_path / "cache", connect=lambda: None, snapshot_capacity_probe=None)
    retention = SimpleNamespace(epoch=epoch, backend=backend, preview=lambda _: plan,
                                _inventory=lambda: {"test-snapshot": dict(item)})
    manager = maintenance.StorageMaintenanceManager(epoch, backend, retention)
    monkeypatch.setattr(manager, "_restore_checks", lambda _: {})
    return manager, status, plan


def test_maintenance_uses_lease_and_records_receipt(prepared):
    manager, _, _ = prepared
    def native_maintenance(*, native_defaults):
        assert native_defaults
        child = """
import sys
from pathlib import Path
from action_tracker.operations.storage_v5_capacity import Budget
from action_tracker.operations.storage_v5_epoch import RecoveryError

try:
    with Budget(Path(sys.argv[1])).admit(peak=0, final=0):
        raise SystemExit("concurrent archive obtained the capacity lock")
except RecoveryError as error:
    if str(error) != "RECOVERY_WRITER_ACTIVE":
        raise
"""
        subprocess.run([sys.executable, "-B", "-c", child, str(manager.epoch.scratch)],
                       check=True, timeout=45)
        manager.backend.snapshot_capacity_probe()
        return {"status": "PASS"}
    manager.backend.full_maintenance = native_maintenance
    result = manager.run(native_defaults=True)
    assert result["status"] == "PASS"
    assert result["reclaimed_physical_bytes"] == 0
    assert len(list(manager.epoch.root.glob("maintenance-v52/*/receipt.json"))) == 1


@pytest.mark.parametrize("block", ["unarchived", "prepared", "rotation", "retention", "budget"])
def test_maintenance_blocks_before_native_mutation(prepared, block):
    manager, status, plan = prepared
    manager.backend.full_maintenance = lambda **_: pytest.fail("maintenance should be blocked")
    error = RecoveryError
    if block == "unarchived":
        status["unarchived_transactions"] = 1
    elif block == "prepared":
        status["state"] = "PREPARED_RECONCILIATION_REQUIRED"
    elif block == "rotation":
        rotation = manager.epoch.root / "cycles" / "pending"
        rotation.mkdir(parents=True)
        (rotation / "intent.json").touch()
    elif block == "retention":
        plan["candidate_ids"] = ["awaiting-clearance"]
    elif block == "budget":
        manager.epoch.budget = Budget(manager.epoch.scratch, limit=maintenance.MARGIN + 1024)
        error = CapacityExceeded
    with pytest.raises(error):
        manager.run()


@pytest.mark.parametrize("cause", ["inventory", "native-verify"])
def test_maintenance_does_not_publish_pass_after_verification_error(prepared, cause):
    manager, _, _ = prepared
    def native_maintenance(**_):
        if cause == "native-verify":
            raise RecoveryError("NATIVE_SNAPSHOT_CORRUPTION")
        manager.retention._inventory = lambda: {}
        return {"status": "PASS"}
    manager.backend.full_maintenance = native_maintenance
    with pytest.raises(RecoveryError):
        manager.run()
    assert not list(manager.epoch.root.glob("maintenance-v52/*/receipt.json"))
    assert len(list(manager.epoch.root.glob("maintenance-v52/*/failed.json"))) == 1



def test_interrupted_maintenance_has_no_success_and_requires_reverification(prepared):
    manager, _, _ = prepared
    def interrupt(**_):
        raise KeyboardInterrupt()

    manager.backend.full_maintenance = interrupt
    with pytest.raises(KeyboardInterrupt):
        manager.run()
    attempts = manager.epoch.root / "maintenance-v52"
    assert len(list(attempts.glob("*/started.json"))) == 1
    assert not list(attempts.glob("*/receipt.json"))
    manager.backend.full_maintenance = lambda **_: {"status": "PASS"}
    assert manager.run()["status"] == "PASS"
    assert len(list(attempts.glob("*/started.json"))) == 2
    assert len(list(attempts.glob("*/receipt.json"))) == 1
