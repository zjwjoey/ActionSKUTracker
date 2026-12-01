from pathlib import Path
import subprocess
import sys

import pytest

from action_tracker.operations.storage_lifecycle import create_candidate
from action_tracker.operations.storage_v5_capacity import Budget, CapacityExceeded, measure
from action_tracker.operations.storage_v5_epoch import Epoch, RecoveryError, connection, head


def test_scope_includes_edges_and_checks_final(tmp_path):
    (tmp_path / "archive").mkdir()
    for path in ["primary.db", "primary.db-wal", "primary.db-shm", "archive/journal.db", "archive/control"]:
        (tmp_path / path).write_bytes(b"x" * 1000)
    usage = measure(tmp_path)
    assert usage.logical_bytes == 5000
    assert usage.charged_bytes >= max(usage.physical_bytes, usage.logical_bytes)
    budget = Budget(tmp_path, limit=usage.charged_bytes + 5000)
    with pytest.raises(CapacityExceeded, match="V5_SCOPE_CAPACITY_EXCEEDED"):
        with budget.admit(peak=5001, final=0):
            pytest.fail("Oversized task entered")
    with pytest.raises(CapacityExceeded, match="V5_FINAL_RESERVATION_EXCEEDED"):
        with budget.admit(peak=5000, final=0) as lease:
            (tmp_path / "stage").write_bytes(b"x")
            lease.check()
    assert (tmp_path / "primary.db").read_bytes() == b"x" * 1000


def test_reservation_serializes_separate_process(tmp_path):
    child = """
from pathlib import Path
import sys
from action_tracker.operations.storage_v5_capacity import Budget
from action_tracker.operations.storage_v5_epoch import RecoveryError
try:
    with Budget(Path(sys.argv[1])).admit(peak=0, final=0):
        pass
except RecoveryError as exc:
    sys.exit(31 if str(exc) == 'RECOVERY_WRITER_ACTIVE' else 32)
"""
    budget = Budget(tmp_path)
    with budget.admit(peak=0, final=0):
        assert subprocess.run([sys.executable, "-c", child, str(tmp_path)], timeout=30).returncode == 31
    assert subprocess.run([sys.executable, "-c", child, str(tmp_path)], timeout=30).returncode == 0


def test_capacity_rejects_transaction_without_advancing_head(tmp_path):
    scratch = tmp_path / "scope"
    create_candidate(scratch, protected_roots=[])
    workspace = scratch / "task-budget"
    workspace.mkdir()
    epoch = Epoch(scratch, workspace)
    with connection(epoch.database, new=True) as db:
        db.execute("CREATE TABLE item(value BLOB)")
    epoch.initialize(database_id="size-gate")
    too_small = Epoch(scratch, workspace, budget=Budget(scratch, limit=measure(scratch).charged_bytes))
    with pytest.raises(CapacityExceeded, match="V5_SCOPE_CAPACITY_EXCEEDED"):
        with too_small.transaction(task_id="t", run_id="r", batch_id="b"):
            pytest.fail("No write permit")
    with connection(epoch.database) as db:
        assert head(db)["sequence"] == 0


def test_baseline_copy_detects_new_capacity_pressure_and_resumes(tmp_path):
    scope = tmp_path / "scope"
    create_candidate(scope, protected_roots=[])
    root = scope / "task"
    root.mkdir()
    budget = Budget(scope, limit=32 * 1024**2)
    epoch = Epoch(scope, root, budget=budget)
    with connection(epoch.database, new=True) as db:
        db.execute("CREATE TABLE item(value BLOB)")
        db.execute("INSERT INTO item VALUES(zeroblob(2097152))")
    actor = scope / "new-fixture-allocation"

    def add_external_space(point):
        if point == "baseline-copy-progress" and not actor.exists():
            with actor.open("xb") as stream:
                stream.truncate(32 * 1024**2)

    with pytest.raises(CapacityExceeded, match="V5_PEAK_RESERVATION_EXCEEDED"):
        epoch.initialize(database_id="copy-capacity", failpoint=add_external_space)
    assert actor.exists()
    assert not epoch.log.exists()
    assert not (epoch.root / "baseline-built.json").exists()
    with connection(epoch.database) as source:
        assert source.execute("SELECT length(value) FROM item").fetchone()[0] == 2097152
        assert head(source)["sequence"] == 0
    actor.unlink()
    assert epoch.initialize(database_id="copy-capacity")["head"]["sequence"] == 0


@pytest.mark.parametrize("operation", ("initialize", "archive", "restore", "restore-archive", "maintenance"))
def test_workflow_preflight_refuses_before_allocating(operation, tmp_path):
    from argparse import Namespace
    from action_tracker.operations.backup_sets import seal, write_immutable
    from action_tracker.operations.storage_v5_archive import ARCHIVED
    from action_tracker.operations.storage_v5_cli import run

    scope = tmp_path / "capacity-scope"
    create_candidate(scope, protected_roots=[])
    root = scope / "test"
    root.mkdir()
    epoch = Epoch(scope, root)
    with connection(epoch.database, new=True) as db:
        db.execute("CREATE TABLE item(id INTEGER PRIMARY KEY)")
    if operation != "initialize":
        epoch.initialize(database_id="fixture")
    repo = scope / "repo"
    repo.mkdir()
    receipt = scope / "receipt.json"
    write_immutable(receipt, seal({"contract": ARCHIVED, "baseline_bytes": 4096, "journal_bytes": 4096}))
    args = Namespace(scope=scope, limit_bytes=measure(scope).charged_bytes,
                     v5_action=operation, workspace=root, database_id="fixture", target="restore-case.sqlite3",
                     sequence=0, commit_id=None, repository=repo, repository_id="a"*64,
                     kopia_executable=Path(sys.executable).resolve(strict=True), receipt=receipt, timeout_seconds=1800,
                     replay_workspace_bytes=None)
    with pytest.raises(CapacityExceeded, match="V5_SCOPE_CAPACITY_EXCEEDED"):
        run(args)
    assert not list(scope.glob("kopia-session-*"))
    assert not (root / args.target).exists()
    assert not epoch.archive.exists()
