from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from action_tracker.operations.storage_lifecycle import create_candidate
from action_tracker.operations.storage_v5_epoch import (
    CommittedWithoutReceipt, Epoch, RecoveryError, TransactionAlreadyCommitted, epoch_lock, head,
)
from action_tracker.operations.storage_v5_archive import archive_epoch, restore_archived
from action_tracker.operations.storage_v5_capacity import Budget
from action_tracker.operations.storage_v5_cli import configured_candidate
from action_tracker.operations.storage_v51_worker import _executor
from action_tracker.operations.storage_v52_fingerprint import persistent_table_fingerprints
from action_tracker.operations.storage_v5_changes import HEAD_TABLE, schema_hash
from action_tracker.operations import storage_v52_activation as activation


@pytest.fixture
def epoch(tmp_path):
    scratch = tmp_path / "candidate"
    create_candidate(scratch, protected_roots=[])
    lab = scratch / "task-fixture"
    lab.mkdir()
    candidate = Epoch(scratch, lab)
    with closing(sqlite3.connect(candidate.database)) as db, db:
        db.executescript("""
            CREATE TABLE items(id INTEGER PRIMARY KEY AUTOINCREMENT, value BLOB);
            CREATE TABLE commit_batches(commit_id TEXT PRIMARY KEY, committed_at TEXT, status TEXT);
            INSERT INTO items(value) VALUES(x'01');
            INSERT INTO commit_batches VALUES('base', '2026-01-01', 'COMMITTED');
        """)
    candidate.initialize(database_id="action-fixture")
    return candidate


def append(epoch, key, *, failpoint=None):
    kwargs = {"failpoint": failpoint} if failpoint else {}
    with epoch.transaction(task_id=f"task-{key}", run_id=f"run-{key}", batch_id=f"batch-{key}", **kwargs) as db:
        db.execute("INSERT INTO items(value) VALUES(?)", (key.encode(),))
        db.execute("INSERT INTO commit_batches VALUES(?,?,'COMMITTED')", (key, f"2026-01-{key}"))


def read(target):
    with closing(sqlite3.connect(target)) as db:
        return head(db), db.execute("SELECT id,value FROM items ORDER BY id").fetchall()


def fail_at(point):
    def fail(actual):
        if actual == point:
            raise RuntimeError(actual)
    return fail


@pytest.mark.skipif(os.name != "nt", reason="Windows path length regression")
def test_windows_immutable_receipt_staging_can_exceed_max_path(tmp_path):
    from action_tracker.operations.backup_sets import read_json, write_immutable

    parent_size = len(str(tmp_path).encode("utf-16-le")) // 2
    path = tmp_path / ("a" * (230 - parent_size - 1)) / "operations.json"
    write_immutable(path, {"status": "PASS"})
    assert read_json(path) == {"status": "PASS"}
    assert list(path.parent.iterdir()) == [path]


def test_existing_nonempty_database_stays_at_its_bound_path(tmp_path):
    scratch = tmp_path / "candidate"
    create_candidate(scratch, protected_roots=[])
    workspace = scratch / "recovery"
    workspace.mkdir()
    primary = scratch / "legacy.sqlite3"
    with closing(sqlite3.connect(primary)) as db, db:
        db.executescript("""
            CREATE TABLE items(id INTEGER PRIMARY KEY, value BLOB);
            CREATE TABLE commit_batches(commit_id TEXT PRIMARY KEY, committed_at TEXT, status TEXT);
            INSERT INTO items VALUES(1, x'01');
            INSERT INTO commit_batches VALUES('base', '2026-01-01', 'COMMITTED');
        """)
        legacy_tables = persistent_table_fingerprints(db)
    settings = {"enabled": True, "mode": "isolated-candidate", "scope": str(scratch),
                "workspace": str(workspace), "existing_database": str(primary)}
    epoch = configured_candidate({"storage_v5": settings}, primary)
    epoch.initialize(database_id="isolated-existing")
    assert read(epoch.base) == read(primary)
    with closing(sqlite3.connect(primary)) as db:
        adopted = persistent_table_fingerprints(db)
    assert adopted.pop(HEAD_TABLE)["row_count"] == 1
    assert adopted == legacy_tables
    append(epoch.reopen(), "02")
    assert read(primary)[0]["business_commit"] == "02"
    assert not (workspace / "working.sqlite3").exists()
    executor = _executor({"repository": "", "repository_id": "", "kopia_executable": ""})
    result = executor("rotation-plan", epoch)
    assert result["head"]["sequence"] == 1
    target = workspace / "restore-bound.sqlite3"
    assert epoch.reopen().restore(target, sequence=1)["status"] == "PASS"
    assert read(target) == read(primary)
    with pytest.raises(RecoveryError, match="PRODUCTION_ACTIVATION_NOT_AVAILABLE"):
        configured_candidate({"storage_v5": {**settings, "mode": "production"}}, primary)


def test_existing_database_binding_rejects_other_scope_or_ambiguous_workspace(tmp_path):
    scratch = tmp_path / "candidate"
    create_candidate(scratch, protected_roots=[])
    workspace = scratch / "recovery"
    workspace.mkdir()
    outside = tmp_path / "outside.sqlite3"
    outside.touch()
    with pytest.raises(RecoveryError, match="OUTSIDE_OWNED_BUDGET"):
        Epoch(scratch, workspace, budget=Budget(scratch), existing_database=outside)
    primary = scratch / "legacy.sqlite3"
    primary.touch()
    (workspace / "working.sqlite3").touch()
    with pytest.raises(RecoveryError, match="SECOND_DATABASE"):
        Epoch(scratch, workspace, budget=Budget(scratch), existing_database=primary)


@pytest.fixture
def adoption_fixture(tmp_path, monkeypatch):
    primary = tmp_path / "runtime" / "db" / "action_tracker.db"
    primary.parent.mkdir(parents=True)
    state = primary.parent / "v52-recovery"
    state.mkdir()
    with closing(sqlite3.connect(primary)) as db, db:
        db.executescript("""
            CREATE TABLE items(id INTEGER PRIMARY KEY, value BLOB);
            CREATE TABLE commit_batches(commit_id TEXT PRIMARY KEY, committed_at TEXT, status TEXT);
            INSERT INTO items VALUES(1, x'01');
            INSERT INTO commit_batches VALUES('base', '2026-01-01', 'COMMITTED');
        """)
        schema = schema_hash(db)
    repository = tmp_path / "separate-repository"
    repository.mkdir()
    path = SimpleNamespace(primary=primary, state=state, repository=repository)
    info = primary.stat()
    grant = {"database_id": "adoption-fixture", "business_commit": "base", "schema_sha256": schema,
             "document_sha256": "f" * 64, "repository_id": "a" * 64, "archive_limit_bytes": 10**9,
             "primary_file_identity": f"{info.st_dev}:{info.st_ino}"}
    monkeypatch.setattr(activation, "read_pinned_grant", lambda root: (path, grant))
    monkeypatch.setattr(activation, "_verify_adoption_authority", lambda paths, grant: grant["repository_id"])
    monkeypatch.setattr(activation, "_verify_window", lambda grant: None)
    return primary, state, grant


def test_production_adoption_resumes_at_same_head_and_same_baseline(tmp_path, adoption_fixture):
    primary, state, grant = adoption_fixture
    with pytest.raises(RuntimeError, match="baseline-head-published"):
        activation.bootstrap_production_epoch(tmp_path, failpoint=fail_at("baseline-head-published"))
    first, rows = read(primary)
    assert rows == [(1, b"\x01")]
    assert first["business_commit"] == "base" and first["sequence"] == 0
    assert (state / "production-adoption-intent.json").is_file()
    assert not (state / "production-adoption-receipt.json").exists()
    receipt = activation.bootstrap_production_epoch(tmp_path)
    assert receipt == activation.bootstrap_production_epoch(tmp_path)
    assert receipt["head"] == first
    assert receipt["legacy_table_count"] == 2
    assert read(state / "baseline" / "baseline.sqlite3") == (first, rows)
    assert not (state / "working.sqlite3").exists()
    grant["document_sha256"] = "e" * 64
    with pytest.raises(RecoveryError, match="INTENT_MISMATCH"):
        activation.bootstrap_production_epoch(tmp_path)


def test_production_adoption_refuses_same_commit_with_drifted_rows(tmp_path, adoption_fixture):
    primary, state, _ = adoption_fixture
    with pytest.raises(RuntimeError, match="baseline-head-published"):
        activation.bootstrap_production_epoch(tmp_path, failpoint=fail_at("baseline-head-published"))
    with closing(sqlite3.connect(primary)) as db, db:
        db.execute("UPDATE items SET value=x'02'")
    with pytest.raises(RecoveryError, match="LEGACY_DATA_CHANGED"):
        activation.bootstrap_production_epoch(tmp_path)
    assert not (state / "production-adoption-receipt.json").exists()


def test_production_adoption_rechecks_head_inside_writer_lock(tmp_path, adoption_fixture, monkeypatch):
    primary, state, _ = adoption_fixture
    initialize = Epoch.initialize

    def drift(epoch, **kwargs):
        with closing(sqlite3.connect(primary)) as db, db:
            db.execute("INSERT INTO commit_batches VALUES('late', '2026-01-02', 'COMMITTED')")
        return initialize(epoch, **kwargs)

    monkeypatch.setattr(Epoch, "initialize", drift)
    with pytest.raises(RecoveryError, match="PRIMARY_HEAD_CHANGED"):
        activation.bootstrap_production_epoch(tmp_path)
    assert not (state / "production-adoption-receipt.json").exists()
    with closing(sqlite3.connect(primary)) as db:
        assert db.execute("SELECT 1 FROM sqlite_schema WHERE name=?", (HEAD_TABLE,)).fetchone() is None


def test_production_archive_blocks_without_baseline_proof(tmp_path, adoption_fixture, monkeypatch):
    from action_tracker.operations import storage_v52_bootstrap_archive as bootstrap
    from action_tracker.operations import storage_v52_production as production
    from action_tracker.operations.storage_v5_cli import configured_recovery

    primary, state, grant = adoption_fixture
    paths = activation.read_pinned_grant(tmp_path)[0]
    monkeypatch.setattr(bootstrap, "read_pinned_grant", activation.read_pinned_grant)
    monkeypatch.setattr(bootstrap, "_verify_adoption_authority", activation._verify_adoption_authority)
    grant["archive_limit_bytes"] = 0
    with pytest.raises(RecoveryError, match="ARCHIVE_BUDGET_REQUIRED"):
        bootstrap.bootstrap_and_prove_production_archive(tmp_path)
    assert not (state / "production-adoption-intent.json").exists()
    with closing(sqlite3.connect(primary)) as db:
        assert db.execute("SELECT 1 FROM sqlite_schema WHERE name=?", (HEAD_TABLE,)).fetchone() is None
    with pytest.raises(RecoveryError, match="production-archive-ready.json"):
        bootstrap.read_verified_bootstrap(paths, grant)
    monkeypatch.setattr(production, "read_pinned_grant", activation.read_pinned_grant)
    cfg = {"project_root": tmp_path, "storage_v5": {"enabled": True, "mode": "production"}}
    with pytest.raises(RecoveryError, match="production-archive-ready.json"):
        configured_recovery(cfg, primary)


def test_production_worker_rejects_restore_against_primary_and_retirement(tmp_path):
    from action_tracker.operations.storage_v52_production import ProductionArchiveBinding, ProductionEpoch
    from action_tracker.operations.storage_v5_cli import require_recovery_outputs

    scope = tmp_path / "db"
    scope.mkdir()
    primary = scope / "action_tracker.db"
    with closing(sqlite3.connect(primary)) as database:
        database.execute("CREATE TABLE demo(sku TEXT)")
    root = scope / "v52-recovery"
    root.mkdir()
    repository = tmp_path / "repository"
    repository.mkdir()
    paths = SimpleNamespace(root=tmp_path, primary=primary, state=root, repository=repository)
    master = tmp_path / "runtime" / "master.xlsx"
    binding = ProductionArchiveBinding(paths, {"archive_limit_bytes": 10**9}, {},
                                       approved_paths={"master": master})
    epoch = ProductionEpoch(binding)
    cfg = {"project_root": tmp_path, "paths": {"master": master, "temp": tmp_path / "transient"}}
    require_recovery_outputs(epoch, cfg, master)
    with pytest.raises(RecoveryError, match="OUTPUT_OUTSIDE_DEPLOYMENT"):
        require_recovery_outputs(epoch, {**cfg, "paths": {"master": tmp_path / "replaced.xlsx"}})
    for action, message in (("restore-archive", "RESTORE_SCOPE_INVALID"),
                            ("retire", "ACTION_NOT_AUTHORIZED"),
                            ("maintenance", "ACTION_NOT_AUTHORIZED")):
        args = SimpleNamespace(v5_action=action, scope=scope, workspace=root, limit_bytes=10**10)
        with pytest.raises(RecoveryError, match=message):
            binding.worker_epoch(args, epoch)


def test_production_archive_independently_restores_before_ready(tmp_path, adoption_fixture, monkeypatch):
    from contextlib import contextmanager

    from action_tracker.operations import storage_v52_bootstrap_archive as bootstrap
    from action_tracker.operations.backup_sets import read_json, seal

    primary, state, grant = adoption_fixture
    paths = activation.read_pinned_grant(tmp_path)[0]
    monkeypatch.setattr(bootstrap, "read_pinned_grant", activation.read_pinned_grant)
    monkeypatch.setattr(bootstrap, "_verify_adoption_authority", activation._verify_adoption_authority)
    monkeypatch.setattr(bootstrap, "_verify_window", activation._verify_window)
    repository = Repository()
    repository.config = SimpleNamespace(expected_repository_id=grant["repository_id"])
    repository.repository_status = lambda: {"repository_id": grant["repository_id"]}
    opened = []

    @contextmanager
    def isolated_session(paths, grant, budget, *, readonly, reservation):
        opened.append(readonly)
        yield repository, SimpleNamespace(check=lambda: None)

    monkeypatch.setattr(bootstrap, "_client_session", isolated_session)
    outcome = bootstrap.bootstrap_and_prove_production_archive(tmp_path)
    ready = outcome["recovery"]
    assert outcome["status"] == "PASS" and ready["head"] == read(primary)[0]
    assert opened == [False, True]
    assert bootstrap.read_verified_bootstrap(paths, grant) == ready
    assert bootstrap.prove_initial_production_archive(tmp_path) == ready
    assert opened == [False, True]
    workspace = next(state.glob("worker-restore-activation-*"))
    assert (workspace / "restore-release.json").exists()
    assert not (workspace / "restore-worker.sqlite3").exists()
    proof = workspace / "restore-proof-0.json"
    document = read_json(proof)
    document.pop("document_sha256")
    document["restored"]["foreign_keys"] = "FAILED"
    import json
    proof.write_text(json.dumps(seal(document)), encoding="utf-8")
    with pytest.raises(RecoveryError, match="INDEPENDENT_RESTORE_MISMATCH"):
        bootstrap.read_verified_bootstrap(paths, grant)


def test_legacy_rollback_keeps_latest_commit_and_rejects_stale_restore(tmp_path):
    from action_tracker.operations.backup_sets import seal, write_immutable
    from action_tracker.operations.storage_foundation import sha256_file
    from action_tracker.operations.storage_v5_archive import RESTORED
    from action_tracker.operations.storage_v52_fingerprint import fingerprints_v2
    from action_tracker.operations.storage_v52_rollback import rehearse_legacy_rollback

    scope = tmp_path / "candidate"
    create_candidate(scope, protected_roots=[])
    workspace, independent, legacy = [scope / name for name in ("epoch", "independent", "legacy")]
    for directory in (workspace, independent, legacy):
        directory.mkdir()
    epoch = Epoch(scope, workspace, budget=Budget(scope))
    with closing(sqlite3.connect(epoch.database)) as db, db:
        db.executescript("""
            CREATE TABLE items(id INTEGER PRIMARY KEY, value BLOB);
            CREATE TABLE commit_batches(commit_id TEXT PRIMARY KEY, committed_at TEXT, status TEXT);
            INSERT INTO items VALUES(1,x'00');
            INSERT INTO commit_batches VALUES('base','2026-01-01','COMMITTED');
        """)
        legacy_schema = schema_hash(db)
    epoch.initialize(database_id="legacy-rollback")
    append(epoch, "02")

    staging = workspace / "restore-02.sqlite3"
    result = epoch.restore(staging, sequence=1)
    restored = staging.rename(independent / staging.name)
    with closing(sqlite3.connect(restored)) as db:
        result["fingerprints"] = fingerprints_v2(db)
    result["output_sha256"] = sha256_file(restored)
    proof = independent / "restore-proof-1.json"
    write_immutable(proof, seal({"contract": RESTORED, "restored": result}))
    output = legacy / "rollback-02.sqlite3"
    receipt = rehearse_legacy_rollback(epoch, restored, proof, output, legacy_schema)
    assert receipt["latest_head"]["business_commit"] == "02"
    assert sha256_file(output) == receipt["legacy_output_sha256"]
    with closing(sqlite3.connect(output)) as db:
        assert schema_hash(db) == legacy_schema
        assert db.execute("SELECT value FROM items ORDER BY id").fetchall() == [(b"\x00",), (b"02",)]
    append(epoch, "03")
    stale = legacy / "rollback-stale.sqlite3"
    with pytest.raises(RecoveryError, match="NOT_LATEST_HEAD"):
        rehearse_legacy_rollback(epoch, restored, proof, stale, legacy_schema)
    assert not stale.exists()


def test_restore_commit_chain_forward_reverse_and_idempotent(epoch):
    append(epoch, "02")
    append(epoch, "03")
    with epoch.transaction(task_id="separate", run_id="unknown", batch_id="new") as db:
        db.execute("UPDATE items SET value=? WHERE id=2", (b"same-business-head",))
    target = epoch.root / "restore-fixture.sqlite3"
    assert epoch.restore(target, commit_id="03")["head"]["business_commit"] == "03"
    seq_two = read(target)
    assert seq_two[1] == [(1, b"\x01"), (2, b"02"), (3, b"03")]
    assert epoch.restore(target, sequence=3)["head"]["sequence"] == 3
    assert read(target) == read(epoch.database)
    epoch.restore(target, sequence=2, reverse=True)
    assert read(target) == seq_two
    assert epoch.restore(target, sequence=2)["status"] == "PASS"
    epoch.restore(target, sequence=0, reverse=True)
    assert read(target)[1] == [(1, b"\x01")]


def test_reconciles_prepared_abort_and_success_after_commit(epoch):
    with pytest.raises(RuntimeError, match="prepared"):
        append(epoch, "02", failpoint=fail_at("prepared"))
    assert read(epoch.database)[0]["sequence"] == 0
    with pytest.raises(CommittedWithoutReceipt):
        append(epoch, "03", failpoint=fail_at("committed"))
    assert read(epoch.database)[0]["sequence"] == 1
    with pytest.raises(TransactionAlreadyCommitted) as receipt:
        append(epoch, "03")
    assert receipt.value.sequence == 1
    append(epoch, "04")
    with closing(sqlite3.connect(epoch.log)) as log:
        assert log.execute(
            "SELECT sequence,state FROM transactions ORDER BY rowid"
        ).fetchall() == [(1, "ABORTED"), (1, "COMMITTED"), (2, "COMMITTED")]
    target = epoch.root / "restore-after-reconcile.sqlite3"
    assert epoch.restore(target, sequence=2)["status"] == "PASS"
    assert read(target) == read(epoch.database)


def test_blocks_tampered_chain_writer_conflict_and_ddl(epoch):
    append(epoch, "02")
    with epoch_lock(epoch.lock):
        with pytest.raises(RecoveryError, match="RECOVERY_WRITER_ACTIVE"):
            append(epoch, "03")
    with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
        with epoch.transaction(task_id="migration", run_id="migration", batch_id="migration") as db:
            db.execute("CREATE TABLE forbidden(id)")
    with closing(sqlite3.connect(epoch.log)) as log, log:
        log.execute("UPDATE transactions SET payload=x'00' WHERE sequence=1")
    target = epoch.root / "restore-tampered.sqlite3"
    with pytest.raises(RecoveryError, match="JOURNAL_PAYLOAD_CORRUPT"):
        epoch.restore(target, sequence=1)
    assert not target.exists()


def test_missing_tail_detected_and_disaster_restore_requires_tip(epoch):
    append(epoch, "02")
    append(epoch, "03")
    tip, _ = read(epoch.database)
    retired = epoch.root / "kept-for-test.sqlite3"
    epoch.database.rename(retired)
    target = epoch.root / "restore-disaster.sqlite3"
    with pytest.raises(RecoveryError, match="RESTORE_TIP_WITNESS_REQUIRED"):
        epoch.restore(target, sequence=1)
    assert not target.exists()
    assert epoch.restore(target, sequence=1, expected_tip=tip)["status"] == "PASS"
    with closing(sqlite3.connect(epoch.log)) as log, log:
        log.execute("DELETE FROM transactions WHERE sequence=2")
    target_without_tail = epoch.root / "restore-incomplete.sqlite3"
    with pytest.raises(RecoveryError, match="JOURNAL_TIP_MISMATCH"):
        epoch.restore(target_without_tail, sequence=1, expected_tip=tip)
    assert not target_without_tail.exists()


@pytest.mark.parametrize("point,expected_first,expected_receipt", [
    ("before-prepare", 0, None),
    ("prepared", 0, "ABORTED"),
    ("committed", 1, "COMMITTED"),
    ("receipt", 1, "COMMITTED"),
])
def test_hard_exit_releases_writer_and_recovers_outcome(epoch, point, expected_first, expected_receipt):
    writer = """
import os
from pathlib import Path
import sys
from action_tracker.operations.storage_v5_epoch import Epoch
repo = Epoch(Path(sys.argv[1]), Path(sys.argv[2]))
def die(point):
    if point == sys.argv[3]:
        os._exit(91)
with repo.transaction(task_id='interrupted', run_id='run', batch_id='batch', failpoint=die) as db:
    db.execute("INSERT INTO items(value) VALUES(x'02')")
"""
    process = subprocess.run([sys.executable, "-c", writer, str(epoch.scratch), str(epoch.root), point],
                             capture_output=True, timeout=30)
    assert process.returncode == 91, process.stderr.decode(errors="replace")
    assert read(epoch.database)[0]["sequence"] == expected_first
    append(epoch, "03")
    with closing(sqlite3.connect(epoch.log)) as journal:
        states = journal.execute("SELECT state FROM transactions ORDER BY rowid").fetchall()
    assert states == ([(expected_receipt,)] if expected_receipt else []) + [("COMMITTED",)]
    target = epoch.root / "restore-after-hard-exit.sqlite3"
    epoch.restore(target, sequence=expected_first + 1)
    assert read(target) == read(epoch.database)
    assert not epoch.archive.exists()


class Repository:
    config = SimpleNamespace(expected_repository_id="test-repository")

    def __init__(self):
        self.snapshots = {}

    def repository_status(self):
        return {"repository_id": "test-repository"}

    def create_snapshot(self, source, *, backup_set_id, upload_limit_bytes, resume_only):
        current = {item.name: item.read_bytes() for item in source.iterdir()}
        if backup_set_id in self.snapshots:
            assert current == self.snapshots[backup_set_id]
        else:
            assert not resume_only
            self.snapshots[backup_set_id] = current
        return {"snapshot_id": backup_set_id}

    def verify_snapshot(self, snapshot_id):
        return {"status": "SNAPSHOT_VERIFIED", "file_count": len(self.snapshots[snapshot_id])}

    def list_snapshots(self, *, backup_set_id=None):
        return [{"snapshot_id": key} for key in self.snapshots if backup_set_id is None or key == backup_set_id]

    def delete_verified_v5_journal_snapshot(self, snapshot_id):
        assert snapshot_id.startswith("v5-journal-")
        del self.snapshots[snapshot_id]

    def restore_snapshot(self, snapshot_id, target):
        target.mkdir(exist_ok=False)
        for name, data in self.snapshots[snapshot_id].items():
            (target / name).write_bytes(data)


def test_archive_pins_repository_across_prefixes_and_adopts_legacy_receipts(epoch):
    from action_tracker.operations.storage_v5_changes import sha

    first = Repository()
    second = Repository()
    second.config = SimpleNamespace(expected_repository_id="second")
    second.repository_status = lambda: {"repository_id": "second"}
    append(epoch, "02")
    archived = archive_epoch(epoch, first, upload_limit_bytes=1024**2)
    binding = epoch.scratch / "v5-repositories" / f"{sha(archived['tip']['database_id'])}.json"
    assert binding.is_file()
    append(epoch, "03")
    for import_legacy in (False, True):
        if import_legacy:
            binding.unlink()
        with pytest.raises(RecoveryError, match="V5_DATABASE_REPOSITORY_CHANGED"):
            archive_epoch(epoch, second, upload_limit_bytes=1024**2)
        assert not second.snapshots
    archived = archive_epoch(epoch, first, upload_limit_bytes=1024**2)
    assert archived["tip"]["sequence"] == 2
    assert binding.is_file()


def test_v51_worker_rotates_releases_and_restores_multiple_cycles(epoch):
    from action_tracker.operations.storage_v5_archive import restore_archived
    from action_tracker.operations.storage_v5_retention import release_local_baseline, plan
    from action_tracker.operations.storage_v5_rotation import rotate, rotation_due
    from action_tracker.operations.storage_v51_index import recover_segment, segments, segment_path
    from action_tracker.operations.storage_v51_lifecycle import release_local_journal
    from action_tracker.operations.storage_v51_worker import StorageArchiveCoordinator
    from action_tracker.operations.storage_v5_epoch import connection
    from action_tracker.operations.storage_foundation import StorageError

    repository = Repository()
    limit = 1024**2
    interrupt_release = True

    def execute(action, selected, **options):
        nonlocal interrupt_release
        if action == "rotation-plan":
            return rotation_due(selected, max_age_hours=24, max_log_bytes=limit, max_transactions=1,
                                replay_seconds_per_transaction=1, max_replay_seconds=100)
        if action == "archive":
            return {"receipt": archive_epoch(selected, repository, upload_limit_bytes=limit)}
        if action == "rotate":
            return rotate(selected, repository, max_upload_bytes=limit, **options)
        if action == "restore-archive":
            from action_tracker.operations.backup_sets import read_json
            old_journal = options["receipt"].parent.parent / "journal.sqlite3"
            if selected.root.name.endswith("-journal-before"):
                assert old_journal.is_file()
            if selected.root.name.endswith("-after"):
                assert not old_journal.exists()
            return restore_archived(selected, repository, read_json(options["receipt"]),
                                    selected.root / options["target"], sequence=options["sequence"],
                                    with_fingerprints=True)
        if action == "release-local-baseline":
            return {"receipt": release_local_baseline(selected, repository, options["prior_receipt"],
                                                       options["independent_restore_proof"])}
        if action == "release-local-journal" and interrupt_release:
            interrupt_release = False
            return release_local_journal(selected, repository, options["epoch_id"],
                                         options["independent_restore_proof"], preview_hash=options["preview_hash"],
                                         failpoint=fail_at("journal-release-unlinked"))
        return {"receipt": release_local_journal(selected, repository, options["epoch_id"],
                                                 options["independent_restore_proof"],
                                                 preview_hash=options.get("preview_hash"))}

    worker = StorageArchiveCoordinator(epoch, {"trigger_transactions": 1}, {}, execute)
    epoch.coordinator = worker
    old_epoch = read(epoch.database)[0]["epoch_id"]
    append(epoch, "02")
    assert worker._state()["state"] == "ARCHIVE_FAILED", worker._state()
    assert not (epoch.root / "journal.sqlite3").exists()
    assert (epoch.root / "archive" / "local-journal-release-intent.json").is_file()
    assert worker.tick(force=True)["state"] == "ARCHIVED", worker._state()
    append(epoch, "03")
    assert worker._state()["state"] == "ARCHIVED", worker._state()
    assert not (epoch.root / "journal.sqlite3").exists()
    assert len(list((epoch.root / "lifecycle-queue").glob("*.done"))) == 2
    assert plan(epoch, [], epoch_id=old_epoch)["epoch_id"] == old_epoch
    with connection(epoch.log) as journal:
        manifest, _, _ = epoch.verified_chain(journal)
        assert not journal.execute("SELECT 1 FROM sqlite_schema WHERE name='previous_operations'").fetchone()
    index = manifest["operation_index"]
    chain = list(segments(epoch.root, index, manifest["head"]["database_id"]))
    assert [len(item["operations"]) for item in chain] == [1, 1]
    with pytest.raises(TransactionAlreadyCommitted):
        append(epoch, "02")
    index_path = segment_path(epoch.root, index)
    original_index = index_path.read_bytes()
    index_path.write_bytes(original_index.replace(b'"status":"PASS"', b'"status":"FAIL"', 1))
    with pytest.raises(StorageError, match="DOCUMENT_DIGEST_MISMATCH"):
        append(epoch, "04")
    index_path.unlink()
    with pytest.raises(StorageError, match="ASSET_UNAVAILABLE"):
        append(epoch, "04")
    assert recover_segment(epoch, repository, index)["status"] == "PASS"
    with pytest.raises(TransactionAlreadyCommitted):
        append(epoch, "02")


def test_v51_worker_upload_failure_preserves_commit_and_blocks_backlog(epoch):
    from action_tracker.operations.storage_v5_cli import inspect_epoch
    from action_tracker.operations.storage_v51_worker import StorageArchiveCoordinator

    def fail_upload(action, selected, **options):
        if action == "rotation-plan":
            return {"due": []}
        raise RecoveryError("INJECTED_UPLOAD_FAILURE")

    coordinator = StorageArchiveCoordinator(epoch, {"trigger_transactions": 1, "max_unarchived_transactions": 1},
                                            {}, fail_upload)
    epoch.coordinator = coordinator
    append(epoch, "02")
    assert coordinator._state()["state"] == "ARCHIVE_FAILED"
    assert inspect_epoch(epoch)["unarchived_transactions"] == 1
    with pytest.raises(RecoveryError, match="V51_ARCHIVE_BACKLOG_BLOCKED"):
        append(epoch, "03")
    assert read(epoch.database)[0]["business_commit"] == "02"


def test_v51_worker_resumes_interrupted_original_prefix_after_later_commit(epoch):
    from threading import Event

    from action_tracker.operations.storage_v5_archive import pending_prefix_sequences
    from action_tracker.operations.storage_v51_worker import StorageArchiveCoordinator, serve_archive_worker

    repository = Repository()
    append(epoch, "02")
    with pytest.raises(RuntimeError, match="archive-journal-copied"):
        archive_epoch(epoch, repository, upload_limit_bytes=1024**2,
                      failpoint=fail_at("archive-journal-copied"))
    append(epoch, "03")
    assert pending_prefix_sequences(epoch) == [1]

    def execute(action, selected, **options):
        if action == "rotation-plan":
            return {"due": []}
        return {"receipt": archive_epoch(selected, repository, upload_limit_bytes=1024**2, **options)}

    restarted = StorageArchiveCoordinator(epoch, {}, {}, execute)
    stop = Event()
    stop.wait = lambda _: True
    report = serve_archive_worker(restarted, poll_seconds=1, stop=stop)["outcome"]
    assert report["state"] == "ARCHIVED", report
    assert report["last_archived_sequence"] == 2
    assert not pending_prefix_sequences(epoch)
    for sequence in (1, 2):
        assert (epoch.archive / f"receipt-{sequence}.json").is_file()


def test_v51_unverified_content_never_advances_archive_watermark(epoch):
    from action_tracker.operations.storage_v5_cli import inspect_epoch
    from action_tracker.operations.storage_v51_worker import StorageArchiveCoordinator

    repository = Repository()
    verify = repository.verify_snapshot
    repository.verify_snapshot = lambda snapshot: {"status": "MISMATCH", "file_count": 1}

    def execute(action, selected, **options):
        if action == "rotation-plan":
            return {"due": []}
        return {"receipt": archive_epoch(selected, repository, upload_limit_bytes=1024**2, **options)}

    append(epoch, "02")
    restarted = StorageArchiveCoordinator(epoch, {}, {}, execute)
    failure = restarted.tick(force=True)
    assert failure["state"] == "ARCHIVE_FAILED"
    assert failure["reason"] == "V5_ARCHIVE_CONTENT_NOT_VERIFIED"
    assert inspect_epoch(epoch)["last_archived_sequence"] is None
    repository.verify_snapshot = verify
    assert restarted.tick(force=True, reset_retry=True)["state"] == "ARCHIVED"
    assert inspect_epoch(epoch)["last_archived_sequence"] == 1


@pytest.mark.parametrize("interruption", ("rotation-schema-applied", "rotation-after-switch"))
def test_schema_migration_archives_both_schemas_and_recovers_atomic_switch(epoch, interruption):
    import hashlib
    import json

    from action_tracker.operations.storage_v5_changes import schema_hash
    from action_tracker.operations.storage_v5_cli import run
    from action_tracker.cli import build_parser
    from action_tracker.operations.storage_v5_rotation import rotate
    from action_tracker.operations.storage_v5_schema import SchemaMigration

    statements = ["ALTER TABLE items ADD COLUMN flag INTEGER NOT NULL DEFAULT 7",
                  "CREATE INDEX items_flag ON items(flag)", "CREATE TABLE labels (name TEXT PRIMARY KEY) STRICT"]
    with closing(sqlite3.connect(":memory:")) as mirror, closing(sqlite3.connect(epoch.database)) as source:
        source.backup(mirror)
        for statement in statements:
            mirror.execute(statement)
        target_hash = schema_hash(mirror)
    plan_file = epoch.scratch / "approved-schema.json"
    plan_file.write_text(json.dumps(statements), encoding="utf-8")
    digest = hashlib.sha256(plan_file.read_bytes()).hexdigest()
    common = ["storage-v5", "--scope", str(epoch.scratch), "rotation-plan", "--workspace", str(epoch.root),
              "--migration-plan", str(plan_file), "--migration-sha256", digest, "--target-schema-sha256", target_hash]
    assert "SCHEMA_MIGRATION" in run(build_parser().parse_args(common))["due"]
    migration = SchemaMigration.load(plan_file, epoch.scratch, digest, target_hash)
    repository = Repository()
    append(epoch, "02")
    previous = archive_epoch(epoch, repository, upload_limit_bytes=1024**2)
    prior = previous["tip"]
    options = dict(expected_epoch_id=prior["epoch_id"], max_upload_bytes=1024**2, migration=migration)
    with pytest.raises(RuntimeError, match=interruption):
        rotate(epoch, repository, failpoint=fail_at(interruption), **options)
    active = Epoch(epoch.scratch, epoch.root)
    with closing(sqlite3.connect(active.database)) as db:
        switched = interruption == "rotation-after-switch"
        assert (head(db)["schema_hash"] == target_hash) == switched
        assert bool(db.execute("SELECT 1 FROM sqlite_schema WHERE name='items_flag'").fetchone()) == switched
    outcome = rotate(active, repository, **options)
    assert outcome["outcome"] == ("ALREADY_ROTATED" if switched else "ROTATED")
    assert outcome["receipt"]["schema_migration"]["sha256"] == digest
    active = Epoch(epoch.scratch, epoch.root)
    head_after, _ = read(active.database)
    assert head_after["business_commit"] == prior["business_commit"]
    assert head_after["schema_hash"] == target_hash
    append(active, "03")
    destination = active.root / "restore-after-schema.sqlite3"
    assert active.restore(destination, commit_id="03")["head"]["schema_hash"] == target_hash
    with closing(sqlite3.connect(destination)) as db:
        assert db.execute("SELECT flag FROM items ORDER BY id").fetchall() == [(7,), (7,), (7,)]
    old_workspace = epoch.scratch / "task-schema-old-restore"
    old_workspace.mkdir()
    old_epoch = Epoch(epoch.scratch, old_workspace)
    old_target = old_workspace / "restore-before-schema.sqlite3"
    assert restore_archived(old_epoch, repository, previous, old_target, sequence=1)["head"] == prior
    with closing(sqlite3.connect(old_target)) as db:
        assert "flag" not in {row[1] for row in db.execute("PRAGMA table_info(items)")}


@pytest.mark.parametrize("statement", ("ALTER TABLE commit_batches ADD COLUMN hidden TEXT",
                                      "ALTER TABLE items DROP COLUMN value", "CREATE TABLE copy AS SELECT * FROM items"))
def test_schema_migration_denies_unapproved_ddl(epoch, statement):
    from action_tracker.operations.storage_v5_schema import SchemaMigration, apply_migration

    with closing(sqlite3.connect(epoch.database)) as db, db:
        original = head(db)
        db.execute("BEGIN IMMEDIATE")
        with pytest.raises((RecoveryError, sqlite3.DatabaseError), match="NOT_ALLOWED|not authorized"):
            apply_migration(db, SchemaMigration("1" * 64, "2" * 64, (statement,)))
        assert head(db) == original

def test_archive_resumes_older_prefix_after_new_commit(epoch):
    from action_tracker.operations.storage_v5_cli import inspect_epoch

    repository = Repository()
    append(epoch, "02")
    with pytest.raises(RuntimeError, match="archive-content-verified"):
        archive_epoch(epoch, repository, upload_limit_bytes=1048576,
                      failpoint=fail_at("archive-content-verified"))
    attempt = inspect_epoch(epoch)["archive_attempt"]
    assert attempt["state"] == "FAILED"
    assert attempt["error_type"] == "RuntimeError"
    assert attempt["sequence"] == 1

    append(epoch, "03")
    receipt = archive_epoch(epoch, repository, upload_limit_bytes=1048576, resume_only=True)
    assert receipt["tip"]["sequence"] == 1
    proof = inspect_epoch(epoch)
    assert proof["last_archived_sequence"] == 1
    assert proof["unarchived_transactions"] == 1
    assert proof["archive_attempt"] is None

    next_receipt = archive_epoch(epoch, repository, upload_limit_bytes=1048576)
    assert next_receipt["tip"]["sequence"] == 2
    assert next_receipt["baseline_snapshot_id"] == receipt["baseline_snapshot_id"]


def test_archived_replay_reservation_blocks_and_allows_clean_resume(epoch):
    repository = Repository()
    append(epoch, "02")
    with epoch.transaction(task_id="large-replay", run_id="03", batch_id="append") as db:
        db.execute("INSERT INTO items(value) VALUES(zeroblob(262144))")
    receipt = archive_epoch(epoch, repository, upload_limit_bytes=1048576)
    directory = epoch.scratch / "capacity-restore"
    directory.mkdir()
    reader = Epoch(epoch.scratch, directory)
    target = directory / "restore-budget.sqlite3"
    with pytest.raises(RecoveryError, match="RESTORE_TARGET_ALLOCATION_EXCEEDS_RESERVATION"):
        restore_archived(reader, repository, receipt, target, sequence=2, max_target_bytes=1024)
    assert read(target)[0]["sequence"] == 0

    def reject_probe():
        raise RuntimeError("fixture replay budget")

    with pytest.raises(RuntimeError, match="fixture replay budget"):
        restore_archived(reader, repository, receipt, target, sequence=2,
                         max_target_bytes=receipt["baseline_bytes"] + 1048576, capacity_probe=reject_probe)
    assert read(target)[0]["sequence"] == 0
    with pytest.raises(sqlite3.OperationalError) as sqlite_full:
        restore_archived(reader, repository, receipt, target, sequence=2,
                         max_target_bytes=receipt["baseline_bytes"] + 4096)
    assert sqlite_full.value.sqlite_errorcode == sqlite3.SQLITE_FULL
    assert read(target)[0]["sequence"] == 1
    result = restore_archived(reader, repository, receipt, target, sequence=2,
                              max_target_bytes=receipt["baseline_bytes"] + 1048576, capacity_probe=lambda: None)
    assert result["integrity"] == result["foreign_keys"] == "PASS"
    assert read(target) == read(epoch.database)


def test_archive_reuses_base_and_restores_without_working_db(epoch):
    repository = Repository()
    append(epoch, "02")
    first = archive_epoch(epoch, repository, upload_limit_bytes=1048576)
    assert archive_epoch(epoch, repository, upload_limit_bytes=1048576, resume_only=True) == first
    append(epoch, "03")
    with pytest.raises(RuntimeError, match="archive-content-verified"):
        archive_epoch(epoch, repository, upload_limit_bytes=1048576,
                      failpoint=fail_at("archive-content-verified"))
    second = archive_epoch(epoch, repository, upload_limit_bytes=1048576, resume_only=True)
    assert first["baseline_snapshot_id"] == second["baseline_snapshot_id"]
    assert first["journal_snapshot_id"] != second["journal_snapshot_id"]
    assert len(repository.snapshots) == 3
    disaster = epoch.scratch / "task-disaster"
    disaster.mkdir()
    reader = Epoch(epoch.scratch, disaster)
    target = disaster / "restore-disaster.sqlite3"
    with pytest.raises(RuntimeError, match="restore-baseline-verified"):
        restore_archived(reader, repository, second, target, commit_id="03",
                         failpoint=fail_at("restore-baseline-verified"))
    with pytest.raises(RuntimeError, match="restore-after-replay-commit"):
        restore_archived(reader, repository, second, target, commit_id="03",
                         failpoint=fail_at("restore-after-replay-commit"))
    result = restore_archived(reader, repository, second, target, commit_id="03")
    assert result["integrity"] == result["foreign_keys"] == "PASS"
    assert not reader.database.exists()
    assert not reader.base.exists()
    assert read(target) == read(epoch.database)
    assert restore_archived(reader, repository, second, target, commit_id="03") == result
    from action_tracker.operations.backup_sets import seal
    from action_tracker.operations.storage_v5_retention import plan, retire
    assert plan(epoch, [])["candidates"] == []
    preview = plan(epoch, [disaster / "restore-proof-2.json"])
    assert [candidate["sequence"] for candidate in preview["candidates"]] == [1]
    assert preview["candidates"][0]["requires_reference_clearance"]
    assert len(repository.snapshots) == 3
    clearance = seal({"contract": "STORAGE_V5_RETIREMENT_CLEARANCE_V1",
                      "sequence": 1, "journal_snapshot_id": first["journal_snapshot_id"],
                      "business_reference_count": 0, "holds_cleared": True,
                      "authorization_reference": "isolated unit test", "preview_hash": preview["document_sha256"]})
    proofs = [disaster / "restore-proof-2.json"]
    retired = retire(epoch, repository, clearance, proofs)
    assert retired["local_stage_released"]
    assert not (epoch.archive / "prefix-1" / "journal.sqlite3").exists()
    assert (epoch.archive / "prefix-1.json").exists()
    assert retire(epoch, repository, clearance, proofs) == retired
    assert set(repository.snapshots) == {second["baseline_snapshot_id"], second["journal_snapshot_id"]}
    assert plan(epoch, proofs)["candidates"] == []


@pytest.mark.parametrize("point", ["baseline-head-published", "baseline-copy-progress", "baseline-before-log"])
def test_continues_interrupted_baseline_bootstrap(tmp_path, point):
    scratch = tmp_path / "candidate"
    create_candidate(scratch, protected_roots=[])
    root = scratch / "task-init"
    root.mkdir()
    epoch = Epoch(scratch, root)
    with closing(sqlite3.connect(epoch.database)) as db, db:
        db.execute("CREATE TABLE item(value)")
        db.execute("INSERT INTO item VALUES(42)")
    with pytest.raises(RuntimeError, match=point):
        epoch.initialize(database_id="resume", failpoint=fail_at(point))
    assert epoch.initialize(database_id="resume")["head"]["sequence"] == 0
    assert epoch.initialize(database_id="resume")["head"]["database_id"] == "resume"
    with closing(sqlite3.connect(epoch.base)) as db:
        assert db.execute("SELECT value FROM item").fetchone() == (42,)


def test_baseline_copy_survives_abrupt_worker_exit(tmp_path):
    scope = tmp_path / "candidate"
    create_candidate(scope, protected_roots=[])
    root = scope / "owned"
    root.mkdir()
    epoch = Epoch(scope, root)
    with closing(sqlite3.connect(epoch.database)) as db, db:
        db.execute("CREATE TABLE item(value)")
        db.execute("INSERT INTO item VALUES(randomblob(2097152))")
    script = """
import os, sys
from pathlib import Path
from action_tracker.operations.storage_v5_epoch import Epoch
def crash(point):
    if point == "baseline-copy-progress":
        os._exit(81)
Epoch(Path(sys.argv[1]), Path(sys.argv[2])).initialize(database_id="killed", failpoint=crash)
"""
    result = subprocess.run([sys.executable, "-c", script, str(scope), str(root)],
                            capture_output=True, timeout=60)
    assert result.returncode == 81, result.stderr
    resumed = Epoch(scope, root)
    proof = resumed.initialize(database_id="killed")
    assert proof["head"]["sequence"] == 0 and proof["head"]["database_id"] == "killed"
    with closing(sqlite3.connect(resumed.base)) as db:
        assert db.execute("SELECT length(value) FROM item").fetchone() == (2097152,)


def test_production_backup_step_reuses_named_epoch(epoch, monkeypatch):
    from action_tracker.database.connection import bind_recovery_epoch
    from action_tracker.operations import entry

    class BackupOnly:
        def __init__(self, *, steps, **_):
            self.backup = steps["BACKUP"]

        def run(self, **_):
            step = self.backup()
            return {"status": step.status, "backup": step.details}

    monkeypatch.setattr(entry, "ProductionRunner", BackupOnly)
    monkeypatch.setattr(entry, "database_path", lambda _: epoch.database)
    monkeypatch.setattr(entry, "backup_sqlite", lambda *args, **kwargs: pytest.fail("Per-task backup was called"))
    cfg = {"project_root": epoch.scratch, "paths": {"state": epoch.scratch / "state"}}
    with bind_recovery_epoch(epoch, task_id="isolated-production"):
        outcome = entry.run_production(cfg, business_date="2026-12-01")
    assert outcome["status"] == "SUCCESS"
    assert outcome["backup"]["strategy"] == "STORAGE_V5_SHARED_BASELINE"
    cfg["storage_v5"] = {"enabled": True, "mode": "isolated-candidate",
                         "scope": str(epoch.scratch), "workspace": str(epoch.root)}
    configured = entry.run_production(cfg, business_date="2026-12-01")
    assert configured["backup"]["strategy"] == "STORAGE_V5_SHARED_BASELINE"
    cfg["paths"]["state"] = epoch.scratch.parent / "outside"
    with pytest.raises(ValueError, match="STORAGE_V5_RUNTIME_PATH_OUTSIDE_ISOLATED_SCOPE"):
        entry.run_production(cfg, business_date="2026-12-01")


def test_workflow_production_uses_shared_baseline_and_rejects_target_drift(tmp_path, monkeypatch):
    import json

    from action_tracker.database.production import CommitBundle, ProductionWriter
    from action_tracker.operations import backup
    from action_tracker.workflow_v2.context import new_context
    from action_tracker.workflow_v2.runner import WorkflowV2Runner

    scope = tmp_path / "candidate"
    create_candidate(scope, protected_roots=[])
    root = scope / "workflow"
    root.mkdir()
    epoch = Epoch(scope, root)
    ProductionWriter(epoch.database, role="PRIMARY").commit(CommitBundle(
        "seed", "2026-12-01", "PASS",
        current_products=({"sku": "1001", "name_es": "Caja"},),
    ))
    baseline = epoch.initialize(database_id="workflow")
    cfg = {"project_root": scope, "paths": {"state": scope / "state"},
           "storage_v5": {"enabled": True, "mode": "isolated-candidate",
                          "scope": str(scope), "workspace": str(root)}}
    monkeypatch.setattr(backup, "backup_sqlite", lambda *a, **kw: pytest.fail("Duplicated baseline"))

    def runner():
        return WorkflowV2Runner(root=root, context=new_context(root, business_date="2026-12-01", run_id="one"),
                                records=[], cfg=cfg, temp_db=epoch.database, production_mode=True)

    workflow = runner()
    result = workflow.run()
    assert result.stages["BACKUP"].details["baseline_id"] == baseline["baseline_id"]
    assert runner().run(resume=True).stages["BACKUP"].details["baseline_id"] == baseline["baseline_id"]
    saved = workflow.directory / "workflow_state.json"
    state = json.loads(saved.read_text(encoding="utf-8"))
    alternate = tmp_path / "outside.sqlite3"
    state["context"]["database_path"] = str(alternate)
    saved.write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(ValueError, match="WORKFLOW_RESUME_DATABASE_MISMATCH"):
        runner().run(resume=True)
    assert not alternate.exists()


@pytest.mark.parametrize("damage", ("missing", "duplicate", "order", "hash", "schema", "prepared-unknown"))
def test_blocks_corrupt_journal_or_unknown_state(epoch, damage):
    from action_tracker.operations.storage_foundation import StorageError

    append(epoch, "02")
    append(epoch, "03")
    if damage == "missing":
        epoch.log.rename(epoch.root / "withheld-journal.sqlite3")
        expected = "ASSET_UNAVAILABLE"
    elif damage == "schema":
        with closing(sqlite3.connect(epoch.database)) as db, db:
            db.execute("ALTER TABLE items ADD COLUMN drift TEXT")
        expected = "DATABASE_HEAD_OR_SCHEMA_DRIFT"
    elif damage == "prepared-unknown":
        with pytest.raises(RuntimeError, match="prepared"):
            append(epoch, "04", failpoint=fail_at("prepared"))
        with closing(sqlite3.connect(epoch.database)) as db, db:
            db.execute("UPDATE storage_v5_recovery_head SET tx_id='unknown'")
        with pytest.raises(RecoveryError, match="PREPARED_OUTCOME_UNKNOWN"):
            append(epoch, "05")
        expected = "RECONCILE_PREPARED_BEFORE_RESTORE"
    else:
        with closing(sqlite3.connect(epoch.log)) as log, log:
            if damage == "duplicate":
                log.execute("DROP INDEX active_sequence")
                log.execute("INSERT INTO transactions SELECT 'duplicate',sequence,state,payload,journal_hash,received_at "
                            "FROM transactions WHERE sequence=1")
            elif damage == "order":
                log.execute("UPDATE transactions SET sequence=9 WHERE sequence=1")
                log.execute("UPDATE transactions SET sequence=1 WHERE sequence=2")
                log.execute("UPDATE transactions SET sequence=2 WHERE sequence=9")
            else:
                log.execute("UPDATE transactions SET journal_hash=? WHERE sequence=1", ("0"*64,))
        expected = "JOURNAL_CHAIN_MISMATCH"
    target = epoch.root / "restore-corrupt.sqlite3"
    with pytest.raises((RecoveryError, StorageError), match=expected):
        epoch.restore(target, sequence=1)
    assert not target.exists()
def test_local_baseline_release_preserves_independent_old_commit_restore(epoch):
    from action_tracker.operations.storage_v5_retention import release_local_baseline
    from action_tracker.operations.storage_v5_rotation import rotate

    repository = Repository()
    append(epoch, "02")
    previous = archive_epoch(epoch, repository, upload_limit_bytes=1048576)
    receipt_path = epoch.archive / "receipt-1.json"
    disaster = epoch.scratch / "release-proof"
    disaster.mkdir()
    reader = Epoch(epoch.scratch, disaster)
    target = disaster / "restore-proof.sqlite3"
    restore_archived(reader, repository, previous, target, sequence=1)
    proof_path = disaster / "restore-proof-1.json"
    with pytest.raises(RecoveryError, match="V5_BASELINE_RELEASE_REQUIRES_ROTATED_CYCLE"):
        release_local_baseline(epoch, repository, receipt_path, proof_path)
    rotate(epoch, repository, expected_epoch_id=previous["tip"]["epoch_id"], max_upload_bytes=1048576)
    active = Epoch(epoch.scratch, epoch.root)
    old_snapshots = set(repository.snapshots)
    result = release_local_baseline(active, repository, receipt_path, proof_path)
    assert release_local_baseline(active, repository, receipt_path, proof_path) == result
    assert set(repository.snapshots) == old_snapshots
    assert not epoch.base.exists()
    assert active.base.exists() and epoch.log.exists()
    second = epoch.scratch / "second-independent-proof"
    second.mkdir()
    old_target = second / "restore-old.sqlite3"
    restore_archived(Epoch(epoch.scratch, second), repository, previous, old_target, sequence=1)
    assert read(old_target) == read(target)


def test_rotated_epoch_retention_respects_hold_and_keeps_earlier_commits(epoch):
    from action_tracker.operations.backup_sets import canonical, read_json, seal
    from action_tracker.operations.storage_v5_retention import hold_recovery_point, plan, retire
    from action_tracker.operations.storage_v5_rotation import rotate

    repository = Repository()
    receipts = []
    for version in ("02", "03", "04"):
        append(epoch, version)
        receipts.append(archive_epoch(epoch, repository, upload_limit_bytes=1048576))
    prior_epoch_id = receipts[-1]["tip"]["epoch_id"]
    rehearsal = epoch.scratch / "retention-proof"
    rehearsal.mkdir()
    restore_archived(Epoch(epoch.scratch, rehearsal), repository, receipts[-1],
                     rehearsal / "restore-proof.sqlite3", sequence=3)
    proofs = [rehearsal / "restore-proof-3.json"]
    rotate(epoch, repository, expected_epoch_id=prior_epoch_id, max_upload_bytes=1048576)
    active = Epoch(epoch.scratch, epoch.root)
    stale_preview = plan(active, proofs, epoch_id=prior_epoch_id)
    assert [item["sequence"] for item in stale_preview["candidates"]] == [2, 1]
    hold_recovery_point(active, 1, "isolated pre-repair fixture", epoch_id=prior_epoch_id)
    preview = plan(active, proofs, epoch_id=prior_epoch_id)
    assert {item["sequence"]: item["reason"] for item in preview["held"]}[1] == "MANUAL_HOLD"
    assert [item["sequence"] for item in preview["candidates"]] == [2]
    clearance = {"contract": "STORAGE_V5_RETIREMENT_CLEARANCE_V1",
                 "sequence": 2, "journal_snapshot_id": receipts[1]["journal_snapshot_id"],
                 "business_reference_count": 0, "holds_cleared": True,
                 "authorization_reference": "isolated retirement fixture"}
    with pytest.raises(RecoveryError, match="V5_RETIREMENT_PREVIEW_EXPIRED"):
        retire(active, repository, seal({**clearance, "preview_hash": stale_preview["document_sha256"]}),
               proofs, epoch_id=prior_epoch_id)
    result = retire(active, repository, seal({**clearance, "preview_hash": preview["document_sha256"]}),
                    proofs, epoch_id=prior_epoch_id)
    assert result["local_stage_released"]
    assert receipts[0]["journal_snapshot_id"] in repository.snapshots
    assert receipts[1]["journal_snapshot_id"] not in repository.snapshots
    assert receipts[2]["journal_snapshot_id"] in repository.snapshots
    old = epoch.scratch / "select-retired-commit"
    old.mkdir()
    recovered = restore_archived(Epoch(epoch.scratch, old), repository, receipts[2],
                                 old / "restore-previous.sqlite3", sequence=2)
    assert recovered["head"] == receipts[1]["tip"]
    ready_path = active.generation / "ready.json"
    ready = read_json(ready_path)
    ready.pop("document_sha256")
    ready["prior_head"] = receipts[1]["tip"]
    ready_path.write_bytes(canonical(seal(ready)))
    with pytest.raises(RecoveryError, match="V5_RETENTION_ROTATION_HANDOFF_MISMATCH"):
        plan(active, proofs, epoch_id=prior_epoch_id)


def test_rotation_when_due_skips_kopia_for_healthy_recent_cycle(epoch, monkeypatch):
    from action_tracker.cli import build_parser
    from action_tracker.operations import storage_v5_cli

    monkeypatch.setattr(storage_v5_cli, "backend_config", lambda *_: pytest.fail("Kopia connected"))
    args = build_parser().parse_args([
        "storage-v5", "--scope", str(epoch.scratch), "rotate", "--workspace", str(epoch.root),
        "--expected-epoch-id", read(epoch.database)[0]["epoch_id"], "--when-due",
        "--repository", str(epoch.scratch / "repository"), "--repository-id", "unneeded",
        "--kopia-executable", str(epoch.scratch / "kopia.exe"),
    ])
    assert storage_v5_cli.run(args)["outcome"] == "NOT_DUE"


def test_full_source_scan_requires_an_authenticated_existing_stage(epoch, monkeypatch):
    from action_tracker.cli import build_parser
    from action_tracker.operations.storage_v5_cli import run
    from action_tracker.operations.kopia_backend import KopiaBackend

    def unexpected_connect(*args, **kwargs):
        pytest.fail("A repository connection preceded the stage proof")
    monkeypatch.setattr(KopiaBackend, "connect", unexpected_connect)
    args = build_parser().parse_args([
        "storage-v5", "--scope", str(epoch.scratch), "rotate", "--workspace", str(epoch.root),
        "--expected-epoch-id", read(epoch.database)[0]["epoch_id"], "--allow-full-source-scan",
        "--repository", str(epoch.scratch / "repository"), "--repository-id", "a" * 64,
        "--kopia-executable", str(Path(sys.executable).resolve(strict=True)),
    ])
    with pytest.raises(RecoveryError, match="ROTATION_FULL_SCAN_REQUIRES_VERIFIED_STAGE"):
        run(args)


def test_completed_kopia_session_only_releases_its_cache(epoch):
    from uuid import uuid4
    from action_tracker.operations.storage_v5_cli import _close_kopia_session, _finish_kopia

    workspace = epoch.scratch / f"kopia-session-{uuid4().hex}"
    cache = workspace / "cache"
    cache.mkdir(parents=True)
    (cache / "pack").write_bytes(b"temporary")
    (workspace / "operational-proof.json").write_bytes(b"retained evidence")
    backend = SimpleNamespace(workspace=workspace, disconnect=lambda: {"status": "DISCONNECTED"})
    blocked = _close_kopia_session(backend, epoch.root, workspace)
    assert blocked["status"] == "RETAINED_FOR_REVIEW"
    assert (cache / "pack").exists()
    samples = []
    lease = SimpleNamespace(check=lambda: samples.append((cache / "pack").stat().st_size))
    assert _finish_kopia(backend, epoch.scratch, workspace, lease)["status"] == "RELEASED"
    assert samples == [len(b"temporary")]
    assert not cache.exists()
    assert (workspace / "operational-proof.json").read_bytes() == b"retained evidence"


@pytest.mark.parametrize("interrupt", ("rotation-copy-progress", "rotation-stage-released",
                                       "rotation-before-switch", "rotation-after-switch"))
def test_rotation_recovers_switch_and_preserves_idempotence(epoch, interrupt):
    from action_tracker.operations.storage_v5_rotation import rotate, rotation_due

    repository = Repository()
    append(epoch, "02")
    previous = archive_epoch(epoch, repository, upload_limit_bytes=1048576)
    previous_head = previous["tip"]
    due = rotation_due(epoch, max_age_hours=24, max_log_bytes=1000000, max_transactions=1,
                       replay_seconds_per_transaction=1, max_replay_seconds=10)
    assert due["due"] == ["TRANSACTION_COUNT"]
    with pytest.raises(RuntimeError, match=interrupt):
        rotate(epoch, repository, expected_epoch_id=previous_head["epoch_id"], max_upload_bytes=1048576,
               failpoint=fail_at(interrupt))
    active = Epoch(epoch.scratch, epoch.root)
    current, rows = read(active.database)
    if interrupt != "rotation-after-switch":
        assert current == previous_head
    result = rotate(active, repository, expected_epoch_id=previous_head["epoch_id"], max_upload_bytes=1048576)
    assert result["status"] == "PASS"
    assert len(repository.snapshots) == 5
    assert len([key for key in repository.snapshots if key.startswith("v51-index-")]) == 1
    active = Epoch(epoch.scratch, epoch.root)
    assert read(active.database)[0]["epoch_id"] != previous_head["epoch_id"]
    assert read(active.database)[1] == rows
    assert active.archive.is_relative_to(active.generation)
    with pytest.raises(TransactionAlreadyCommitted):
        append(active, "02")
    append(active, "03")
    restore = active.root / "restore-next-cycle.sqlite3"
    assert active.restore(restore, commit_id="03")["sequence"] == 1
    assert read(restore) == read(active.database)


@pytest.mark.parametrize("drift", (None, "head", "file"))
def test_rotation_retry_counts_verified_staged_copy_once(epoch, drift):
    from action_tracker.operations.storage_v5_rotation import rotate, staged_rotation_head

    repository = Repository()
    append(epoch, "02")
    previous = archive_epoch(epoch, repository, upload_limit_bytes=1048576)
    prior = previous["tip"]
    kwargs = {"expected_epoch_id": prior["epoch_id"], "max_upload_bytes": 1048576}
    assert staged_rotation_head(epoch, expected_epoch_id=prior["epoch_id"],
                                repository=previous["repository_id"]) is None
    with pytest.raises(RuntimeError, match="rotation-archive-verified"):
        rotate(epoch, repository, **kwargs, failpoint=fail_at("rotation-archive-verified"))
    staged = staged_rotation_head(epoch, expected_epoch_id=prior["epoch_id"],
                                  repository=previous["repository_id"])
    assert staged == prior
    if drift == "head":
        append(epoch, "03")
        with pytest.raises(RecoveryError, match="ROTATION_STAGED_CAPACITY_HEAD_CHANGED"):
            rotate(epoch, repository, **kwargs, staged_predecessor=staged)
    elif drift == "file":
        next((epoch.root / "cycles").glob("*/baseline/baseline.sqlite3")).unlink()
        with pytest.raises(RecoveryError, match="ROTATION_STAGED_CAPACITY_FILE_CHANGED"):
            rotate(epoch, repository, **kwargs, staged_predecessor=staged)
    else:
        result = rotate(epoch, repository, **kwargs, staged_predecessor=staged,
                        failpoint=fail_at("rotation-copy-progress"))
        assert result["outcome"] == "ROTATED"


def test_parallel_daily_patch_apply_and_recovery_share_writer(tmp_path):
    import json
    from pathlib import Path
    import time

    from action_tracker.database.connection import connect
    from action_tracker.database.immutable_patches import append_patch_event, create_localization_patch
    from action_tracker.database.production import CommitBundle, ProductionWriter
    from action_tracker.services.hashing import localization_source_hash

    scope = tmp_path / "concurrent"
    create_candidate(scope, protected_roots=[])
    root = scope / "scenario"
    root.mkdir()
    epoch = Epoch(scope, root)
    writer = ProductionWriter(epoch.database, role="PRIMARY")
    writer.commit(CommitBundle(
        "seed", "2026-12-01", "PASS",
        current_products=({"sku": "1001", "name_es": "Caja"},),
        localization_updates=({"sku": "1001", "language": "es", "name": "Caja"},
                              {"sku": "1001", "language": "zh", "name": "盒子"}),
    ))
    digest = localization_source_hash({"name_es": "Caja"})
    create_localization_patch(epoch.database, patch_id="apply-seed", official_sku="1001", language="zh",
                              field_name="name", old_value="盒子", new_value="箱子", source_hash=digest,
                              source_allowlist=["MANUAL"], created_by="fixture")
    append_patch_event(epoch.database, patch_id="apply-seed", event_type="PATCH_APPROVED",
                       actor="human:fixture", evidence={"source_name":"MANUAL", "field_name":"name"})
    epoch.initialize(database_id="parallel")
    script = """
import contextlib, json, sys, time
from pathlib import Path
from action_tracker.database.connection import bind_recovery_epoch, connect
from action_tracker.database.immutable_patches import create_localization_patch
from action_tracker.database.production import CommitBundle, ProductionWriter, apply_approved_localization_patches
from action_tracker.operations.storage_v5_capacity import Budget
from action_tracker.operations.storage_v5_cli import inspect_epoch
from action_tracker.operations.storage_v5_epoch import Epoch, business_head, RecoveryError
scope, root, kind = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
recovery=Epoch(scope,root,budget=Budget(scope))
if kind == 'daily':
    native = recovery.transaction
    @contextlib.contextmanager
    def hold(**kwargs):
        with native(**kwargs) as db:
            (root/'writer-started').touch(exist_ok=False)
            until=time.monotonic()+90
            while not (root/'writer-release').exists():
                if time.monotonic()>until: raise RuntimeError('WRITER_BARRIER_EXPIRED')
                time.sleep(.01)
            yield db
    recovery.transaction=hold
try:
    if kind == 'check':
        output=inspect_epoch(recovery)['status']
    else:
        with connect(recovery.database) as db:
            prior=business_head(db)
        with bind_recovery_epoch(recovery,task_id=kind):
            if kind=='daily':
                output=ProductionWriter(recovery.database,role='PRIMARY').commit(
                    CommitBundle('daily','2026-12-01','PASS',base_commit_id=prior))
            elif kind=='patch':
                output=create_localization_patch(recovery.database,patch_id='parallel-patch',official_sku='1001',
                           language='zh',field_name='spec',old_value='',new_value='1件',source_hash='fixture',
                           source_allowlist=['MANUAL'],created_by='fixture')
            else:
                output=apply_approved_localization_patches(recovery.database,patch_ids=['apply-seed'],
                    expected_base_commit_id=prior, actor='human:fixture',run_id='apply')['commit_id']
    print(json.dumps({'status':'PASS','output':output}))
except RecoveryError as error:
    print(json.dumps({'status':'BLOCKED','reason':str(error)}))
"""

    def command(kind):
        return [sys.executable, "-c", script, str(scope), str(root), kind]

    with subprocess.Popen(command("daily"), stdout=subprocess.PIPE, stderr=subprocess.PIPE) as running:
        try:
            deadline = time.monotonic() + 60
            while not (root / "writer-started").exists() and running.poll() is None and time.monotonic() < deadline:
                time.sleep(.02)
            if not (root / "writer-started").exists():
                (root / "writer-release").touch()
                out, err = running.communicate(timeout=30)
                pytest.fail(f"Writer did not enter guarded transaction: {out!r}, {err!r}")
            children = [
                subprocess.Popen(command(kind), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                for kind in ("patch", "apply", "check")
            ]
            for child in children:
                with child:
                    out, err = child.communicate(timeout=60)
                    assert child.returncode == 0, err
                    assert json.loads(out) == {"status":"BLOCKED","reason":"RECOVERY_WRITER_ACTIVE"}
        finally:
            (root / "writer-release").touch()
        out, err = running.communicate(timeout=30)
        assert running.returncode == 0, err
        assert json.loads(out)["status"] == "PASS"
    for kind in ("patch", "apply", "check"):
        process = subprocess.run(command(kind), capture_output=True, timeout=30)
        assert process.returncode == 0, process.stderr
        assert json.loads(process.stdout)["status"] == "PASS"
    with connect(epoch.database) as live:
        assert head(live)["sequence"] == 3
        assert live.execute("SELECT name FROM product_localizations WHERE language='zh'").fetchone()[0] == "箱子"
    with closing(sqlite3.connect(epoch.log)) as db:
        assert db.execute("SELECT sequence,state FROM transactions ORDER BY sequence").fetchall() == [
            (1,"COMMITTED"),(2,"COMMITTED"),(3,"COMMITTED")]

def test_legacy_backup_cannot_replace_v5_assets(epoch, tmp_path):
    from action_tracker.database.production import ProductionDatabaseError, backup_database
    from action_tracker.operations.storage_foundation import StorageError, sha256_file, verified_backup

    before = sha256_file(epoch.database)
    probe = tmp_path / "should-not-be-created.sqlite3"
    with pytest.raises(StorageError, match="BACKUP_USE_V5_EPOCH"):
        verified_backup(epoch.database, probe, run_id="duplicate")
    with pytest.raises(ProductionDatabaseError, match="DB_BACKUP_USE_V5_EPOCH"):
        backup_database(epoch.database, probe)
    ordinary = tmp_path / "ordinary.sqlite3"
    with closing(sqlite3.connect(ordinary)) as db, db:
        db.execute("CREATE TABLE fixture(id)")
    with pytest.raises(ProductionDatabaseError, match="DB_BACKUP_TARGET_MANAGED_BY_V5"):
        backup_database(ordinary, epoch.database)
    assert sha256_file(epoch.database) == before and not probe.exists()
