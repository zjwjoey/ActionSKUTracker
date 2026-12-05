"""Shared SQLite recovery epoch for isolated V5 trials.

Business data and the single recovery head commit in one SQLite transaction.
A separate durable, compressed SQLite journal records prepared evidence and
receipts. Only a verified head can resolve a prepared transaction.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
from time import monotonic
import uuid
import zlib
from contextlib import nullcontext

from .backup_sets import read_json, safe_path, validate_seal, write_immutable
from .storage_foundation import read_database, sha256_file
from .storage_lifecycle import require_candidate
from .storage_v5_changes import (
    HEAD_TABLE, Capture, canonical, replay_deltas, schema_hash, sha, verify_boundary,
)
from .storage_v51_index import find_operation


HEAD_DDL = f"""CREATE TABLE {HEAD_TABLE} (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
    database_id TEXT NOT NULL, epoch_id TEXT NOT NULL, schema_hash TEXT NOT NULL,
    sequence INTEGER NOT NULL CHECK (sequence>=0),
    tx_id TEXT NOT NULL, journal_hash TEXT NOT NULL, business_commit TEXT
) STRICT"""
JOURNAL_DDL = """
CREATE TABLE epoch_info (singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                         manifest TEXT NOT NULL) STRICT;
CREATE TABLE transactions (
  tx_id TEXT PRIMARY KEY, sequence INTEGER NOT NULL CHECK(sequence>0),
  state TEXT NOT NULL CHECK(state IN ('PREPARED','COMMITTED','ABORTED')),
  payload BLOB NOT NULL, journal_hash TEXT NOT NULL, received_at TEXT
) STRICT;
CREATE UNIQUE INDEX active_sequence ON transactions(sequence) WHERE state <> 'ABORTED';
"""


class RecoveryError(RuntimeError):
    pass


class CommittedWithoutReceipt(RecoveryError):
    pass


class TransactionAlreadyCommitted(RecoveryError):
    def __init__(self, transaction_id: str, sequence: int):
        super().__init__("TRANSACTION_ALREADY_COMMITTED")
        self.transaction_id = transaction_id
        self.sequence = sequence


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def connection(path: Path, *, new: bool = False):
    path = safe_path(path, file=not new)
    if new:
        path.open("xb").close()
    db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=3, isolation_level=None)
    try:
        db.execute("PRAGMA synchronous=EXTRA")
        db.execute("PRAGMA foreign_keys=ON")
        yield db
    finally:
        db.close()


@contextmanager
def epoch_lock(path: Path):
    path = safe_path(path, file=path.exists())
    with path.open("a+b") as stream:
        stream.seek(0)
        if os.name == "nt":
            import msvcrt
            lock = lambda: msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            unlock = lambda: msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            lock = lambda: fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            unlock = lambda: fcntl.flock(stream, fcntl.LOCK_UN)
        try:
            lock()
        except OSError as error:
            raise RecoveryError("RECOVERY_WRITER_ACTIVE") from error
        try:
            yield
        finally:
            unlock()


def business_head(db: sqlite3.Connection) -> str | None:
    if db.execute("SELECT 1 FROM main.sqlite_schema WHERE type='table' AND name='commit_batches'").fetchone() is None:
        return None
    result = db.execute("SELECT commit_id FROM main.commit_batches WHERE status='COMMITTED' "
                        "ORDER BY committed_at DESC,commit_id DESC LIMIT 1").fetchone()
    return result[0] if result else None


def head(db: sqlite3.Connection) -> dict:
    result = db.execute(f"SELECT database_id,epoch_id,schema_hash,sequence,tx_id,journal_hash,business_commit "
                        f"FROM main.{HEAD_TABLE} WHERE singleton=1").fetchone()
    if result is None:
        raise RecoveryError("RECOVERY_HEAD_MISSING")
    names = ("database_id", "epoch_id", "schema_hash", "sequence", "tx_id", "journal_hash", "business_commit")
    item = dict(zip(names, result))
    if item["business_commit"] != business_head(db) or item["schema_hash"] != schema_hash(db):
        raise RecoveryError("DATABASE_HEAD_OR_SCHEMA_DRIFT")
    return item


def set_head(db: sqlite3.Connection, item: dict) -> None:
    db.execute(f"UPDATE main.{HEAD_TABLE} SET sequence=:sequence,tx_id=:tx_id,journal_hash=:journal_hash,"
               "business_commit=:business_commit WHERE singleton=1", item)


def healthy(db: sqlite3.Connection, *, full: bool) -> None:
    if full and db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise RecoveryError("RESTORED_INTEGRITY_FAILED")
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise RecoveryError("RESTORED_FOREIGN_KEYS_FAILED")


def is_read_pragma(name, value) -> bool:
    if name in {"table_info", "table_xinfo", "index_info", "index_xinfo", "foreign_key_list",
                "foreign_key_check", "integrity_check", "quick_check"}:
        return True
    return value is None and name in {"application_id", "data_version", "foreign_keys",
                                      "freelist_count", "page_count", "page_size", "user_version"}


def write_authorizer(action, first, second, database, source):
    changes = {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE}
    if action in changes:
        if database == "main" and first != HEAD_TABLE:
            return sqlite3.SQLITE_OK
        if database == "temp" and first == "_storage_v5_delta" and (source or "").startswith("_v5_capture_"):
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY
    if action in {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_RECURSIVE, sqlite3.SQLITE_SAVEPOINT}:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION and second != "load_extension":
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_PRAGMA and is_read_pragma(first, second):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def payload_head(payload, journal_hash):
    return {**payload["before_head"], "sequence": payload["sequence"], "tx_id": payload["tx_id"],
            "journal_hash": journal_hash, "business_commit": payload["after_commit_id"]}


def no_failpoint(_name: str) -> None:
    return None


class Epoch:
    def __init__(self, scratch: Path, root: Path, *, budget=None, transaction_reservation: int = 64 * 1024**2,
                 existing_database: Path | None = None):
        self._configure_layout(require_candidate(scratch), root, budget=budget,
                               transaction_reservation=transaction_reservation,
                               existing_database=existing_database)

    def _configure_layout(self, scratch, root, *, budget, transaction_reservation, existing_database):
        self.scratch = scratch
        if not hasattr(sqlite3.Connection, "setconfig") or sqlite3.sqlite_version_info < (3, 37, 0):
            raise RecoveryError("V5_RECOVERY_REQUIRES_PYTHON312_AND_SQLITE337")
        self.root = safe_path(root, file=False)
        if self.root.parent != self.scratch or not self.root.is_dir():
            raise RecoveryError("RECOVERY_WORKSPACE_NOT_ISOLATED")
        if budget is not None and not self.root.is_relative_to(budget.root):
            raise RecoveryError("RECOVERY_WORKSPACE_OUTSIDE_CAPACITY_SCOPE")
        if type(transaction_reservation) is not int or transaction_reservation <= 0:
            raise RecoveryError("RECOVERY_RESERVATION_INVALID")
        self.budget = budget
        self.coordinator = None
        self.transaction_reservation = transaction_reservation
        self.existing_database = None
        if existing_database is not None:
            path = safe_path(existing_database)
            if (not path.is_relative_to(self.scratch) or path.is_relative_to(self.root)
                    or budget is None or not path.is_relative_to(budget.root)):
                raise RecoveryError("RECOVERY_EXISTING_DATABASE_OUTSIDE_OWNED_BUDGET")
            if (self.root / "working.sqlite3").exists():
                raise RecoveryError("RECOVERY_WORKSPACE_HAS_SECOND_DATABASE")
            self.existing_database = path
        self.database = self.existing_database or self.root / "working.sqlite3"
        self.lock = self.root / "epoch.lock"
        self.generation = self.root
        if self.database.exists():
            with read_database(self.database) as db:
                if db.execute("SELECT 1 FROM main.sqlite_schema WHERE name=? AND type='table'",
                              (HEAD_TABLE,)).fetchone():
                    # A captured object may become stale later. Every writer
                    # still compares its journal to the locked SQLite HEAD.
                    active_id = db.execute(f"SELECT epoch_id FROM main.{HEAD_TABLE} WHERE singleton=1").fetchone()[0]
                    if not re.fullmatch(r"[0-9a-f]{32}", active_id):
                        raise RecoveryError("RECOVERY_EPOCH_ID_INVALID")
                    folder = safe_path(self.root / "cycles" / active_id, file=False)
                    if folder.exists():
                        ready = validate_seal(read_json(safe_path(folder / "ready.json")), "STORAGE_V5_ROTATION_READY_V1")
                        if ready["next_head"]["epoch_id"] != active_id:
                            raise RecoveryError("RECOVERY_ROTATION_ID_MISMATCH")
                        self.generation = folder
        self.log = self.generation / "journal.sqlite3"
        previous_base = self.generation / "baseline.sqlite3"
        self.base = previous_base if previous_base.exists() else self.generation / "baseline" / "baseline.sqlite3"
        self.archive = self.generation / "archive"

    def reopen(self):
        return Epoch(self.scratch, self.root, budget=self.budget,
                     transaction_reservation=self.transaction_reservation,
                     existing_database=self.existing_database)

    def isolated_restore(self, workspace):
        return Epoch(self.scratch, workspace, budget=self.budget)

    def admission(self, *, peak: int, final: int):
        return self.budget.admit(peak=peak, final=final) if self.budget else nullcontext()

    def initialize(self, *, database_id: str, failpoint=no_failpoint, verify_initial=None) -> dict:
        if not database_id:
            raise RecoveryError("DATABASE_ID_REQUIRED")
        built_path = self.root / "baseline-built.json"
        base_reservation = 16 * 1024**2
        if not (built_path.exists() or self.log.exists()):
            base_reservation += self.database.stat().st_size
        with self.admission(peak=base_reservation, final=base_reservation) as lease, epoch_lock(self.lock):
            intent_path = self.root / "baseline-intent.json"
            with connection(self.database) as db:
                db.execute("BEGIN IMMEDIATE")
                exists = db.execute("SELECT 1 FROM main.sqlite_schema WHERE name=? AND type='table'",
                                    (HEAD_TABLE,)).fetchone()
                if verify_initial is not None:
                    verify_initial(db)
                if not exists:
                    if any(path.exists() for path in (self.base, self.log, intent_path)):
                        raise RecoveryError("BASELINE_WORKSPACE_ALREADY_OCCUPIED")
                    db.execute(HEAD_DDL)
                    epoch_id = uuid.uuid4().hex
                    schema = schema_hash(db)
                    commit = business_head(db)
                    anchor = sha({"database_id": database_id, "epoch_id": epoch_id, "schema_hash": schema,
                                  "base_sequence": 0, "base_commit_id": commit})
                    db.execute(f"INSERT INTO main.{HEAD_TABLE} VALUES(1,?,?,?,?,?,?,?)",
                               (database_id, epoch_id, schema, 0, "baseline", anchor, commit))
                    db.commit()
                    failpoint("baseline-head-published")
                else:
                    db.commit()
                initial = head(db)
                if initial["database_id"] != database_id:
                    raise RecoveryError("BASELINE_DATABASE_ID_MISMATCH")
                if self.log.exists():
                    with connection(self.log) as log:
                        meta = log.execute(
                            "SELECT 1 FROM main.sqlite_schema WHERE name='epoch_info' AND type='table'"
                        ).fetchone()
                        if meta:
                            manifest, entries, pending = self.verified_chain(log)
                            tip = entries[-1][1] if entries else manifest["head"]
                            if (pending or initial != tip or manifest["sha256"] != sha256_file(self.base)):
                                raise RecoveryError("BASELINE_ALREADY_INITIALIZED_WITH_DIFFERENT_STATE")
                            return manifest
                        if log.execute("SELECT 1 FROM main.sqlite_schema").fetchone() or not intent_path.is_file():
                            raise RecoveryError("BASELINE_LOG_STATE_UNKNOWN")
                if initial["sequence"] != 0:
                    raise RecoveryError("BASELINE_RESUME_REQUIRES_ZERO_SEQUENCE")
                if (self.base.exists() or built_path.exists()) and not intent_path.exists():
                    raise RecoveryError("BASELINE_FILE_NOT_OWNED")
                write_immutable(intent_path, {"format": "STORAGE_V5_BASELINE_INTENT_V1", "head": initial})
                self.base.parent.mkdir(exist_ok=True)
                if built_path.exists():
                    manifest = read_json(built_path)
                    if (manifest["head"] != initial or manifest["sha256"] != sha256_file(safe_path(self.base))
                            or manifest["bytes"] != self.base.stat().st_size):
                        raise RecoveryError("BASELINE_STAGED_PROOF_MISMATCH")
                else:
                    # The staged file can be partial after a hard interrupt.
                    # Only the directory bound by the existing intent is reused.
                    with connection(self.base, new=not self.base.exists()) as backup:
                        sampled_at = 0.0

                        def observe(_status, _remaining, _total):
                            nonlocal sampled_at
                            failpoint("baseline-copy-progress")
                            if lease and (_remaining == 0 or monotonic() - sampled_at >= 0.25):
                                lease.check()
                                sampled_at = monotonic()
                        db.backup(backup, pages=256, progress=observe)
                        backup.execute("PRAGMA journal_mode=DELETE")
                        if lease:
                            lease.check()
                        healthy(backup, full=True)
                        if head(backup) != initial:
                            raise RecoveryError("BASELINE_IDENTITY_MISMATCH")
                    manifest = {"baseline_id": uuid.uuid4().hex, "head": initial, "sha256": sha256_file(self.base),
                                "bytes": self.base.stat().st_size, "verified_at": now()}
                    write_immutable(built_path, manifest)
            failpoint("baseline-before-log")
            with connection(self.log, new=not self.log.exists()) as log:
                log.executescript("BEGIN IMMEDIATE;\n" + JOURNAL_DDL)
                log.execute("INSERT INTO epoch_info VALUES(1,?)", (canonical(manifest).decode("ascii"),))
                log.commit()
            return manifest

    def verified_chain(self, log: sqlite3.Connection):
        meta = log.execute("SELECT manifest FROM epoch_info WHERE singleton=1").fetchone()
        if meta is None:
            raise RecoveryError("JOURNAL_EPOCH_IDENTITY_MISSING")
        manifest = json.loads(meta[0])
        if canonical(manifest).decode("ascii") != meta[0]:
            raise RecoveryError("JOURNAL_MANIFEST_NOT_CANONICAL")
        if "operation_index" in manifest:
            from .storage_v51_index import segment_path
            index = manifest["operation_index"]
            segment_path(self.root, index)
            anchor = manifest["head"]
            if (manifest["operations_hash"] != index or inherited_operations(log)
                    or anchor["journal_hash"] != sha(["STORAGE_V51_ROTATION", manifest["previous"],
                                                       anchor["epoch_id"], index])):
                raise RecoveryError("V51_OPERATION_INDEX_MANIFEST_MISMATCH")
        elif "operations_hash" in manifest and sha(inherited_operations(log)) != manifest["operations_hash"]:
            raise RecoveryError("JOURNAL_PREDECESSOR_OPERATIONS_HASH_MISMATCH")
        cursor = manifest["head"]
        entries = []
        pending = None
        for tx_id, sequence, state, raw, journal_hash, receipt in log.execute(
            "SELECT tx_id,sequence,state,payload,journal_hash,received_at FROM transactions "
            "WHERE state <> 'ABORTED' ORDER BY sequence"
        ):
            if pending is not None:
                raise RecoveryError("PREPARED_IS_NOT_LAST")
            try:
                content = zlib.decompress(raw)
                payload = json.loads(content)
            except (ValueError, zlib.error) as error:
                raise RecoveryError("JOURNAL_PAYLOAD_CORRUPT") from error
            if (canonical(payload) != content or sha(payload) != journal_hash or
                payload.get("format") != "ACTION_STORAGE_V5_TX1" or
                payload.get("before_head") != cursor or payload.get("tx_id") != tx_id or
                payload.get("sequence") != sequence or sequence != cursor["sequence"] + 1 or
                payload.get("before_commit_id") != cursor["business_commit"] or
                payload.get("previous_journal_hash") != cursor["journal_hash"] or
                (state == "COMMITTED") != bool(receipt)):
                raise RecoveryError("JOURNAL_CHAIN_MISMATCH")
            successor = payload_head(payload, journal_hash)
            if state == "PREPARED":
                pending = (payload, successor)
            else:
                entries.append((payload, successor))
                cursor = successor
        return manifest, entries, pending

    @staticmethod
    def receipt(log: sqlite3.Connection, tx_id: str, status: str) -> None:
        change = log.execute("UPDATE transactions SET state=?,received_at=? WHERE tx_id=? AND state='PREPARED'",
                             (status, now(), tx_id))
        if change.rowcount != 1:
            raise RecoveryError("PREPARED_RECEIPT_CONFLICT")

    def reconcile(self, db: sqlite3.Connection, log: sqlite3.Connection):
        manifest, entries, pending = self.verified_chain(log)
        actual = head(db)
        known = entries[-1][1] if entries else manifest["head"]
        if pending is None:
            if actual != known:
                raise RecoveryError("RECOVERY_HEAD_DOES_NOT_MATCH_JOURNAL")
            return "CURRENT"
        payload, successor = pending
        if actual == known:
            status = "ABORTED"
        elif actual == successor:
            status = "COMMITTED"
        else:
            raise RecoveryError("PREPARED_OUTCOME_UNKNOWN")
        verify_boundary(db, payload["rows"], after=status == "COMMITTED")
        self.receipt(log, payload["tx_id"], status)
        return status

    @contextmanager
    def transaction(self, *, task_id: str, run_id: str, batch_id: str, failpoint=no_failpoint):
        if self.coordinator is not None:
            self.coordinator.before_write()
        with self._transaction(task_id=task_id, run_id=run_id, batch_id=batch_id, failpoint=failpoint) as db:
            yield db
        if self.coordinator is not None:
            self.coordinator.after_write()

    @contextmanager
    def _transaction(self, *, task_id: str, run_id: str, batch_id: str, failpoint):
        if any(not isinstance(value, str) or not value for value in (task_id, run_id, batch_id)):
            raise RecoveryError("MISSING_TASK_IDENTITY")
        reservation = self.transaction_reservation
        with (self.admission(peak=reservation, final=reservation) as lease, epoch_lock(self.lock),
              connection(self.database) as db, connection(self.log) as log):
            db.execute("PRAGMA temp_store=MEMORY")
            if lease:
                page_size = db.execute("PRAGMA page_size").fetchone()[0]
                pages = db.execute("PRAGMA page_count").fetchone()[0]
                db.execute(f"PRAGMA max_page_count={pages + reservation // (4 * page_size)}")
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA recursive_triggers=ON")
            db.execute("BEGIN IMMEDIATE")
            committed = receipt_written = False
            try:
                self.reconcile(db, log)
                manifest, existing, _ = self.verified_chain(log)
                if self.coordinator is not None:
                    self.coordinator.check_locked(log, manifest, existing)
                inherited = inherited_operations(log)
                operation_key = sha([task_id, run_id, batch_id])
                closed = find_operation(self.root, manifest.get("operation_index"),
                                        manifest["head"]["database_id"], operation_key)
                if closed is not None:
                    raise TransactionAlreadyCommitted(*closed)
                for key, tx_id, sequence in inherited:
                    if key == operation_key:
                        raise TransactionAlreadyCommitted(tx_id, sequence)
                for payload, prior_state in existing:
                    if (payload["task_id"], payload["run_id"], payload["batch_id"]) == (task_id, run_id, batch_id):
                        raise TransactionAlreadyCommitted(payload["tx_id"], prior_state["sequence"])
                prior = head(db)
                capture = Capture(db)
                db.set_authorizer(write_authorizer)
                try:
                    yield db
                finally:
                    db.set_authorizer(None)
                rows = capture.finish()
                current = business_head(db)
                if not rows and current == prior["business_commit"]:
                    db.rollback()
                    return
                failpoint("before-prepare")
                payload = {
                    "format": "ACTION_STORAGE_V5_TX1", "tx_id": uuid.uuid4().hex,
                    "sequence": prior["sequence"] + 1, "before_head": prior,
                    "previous_journal_hash": prior["journal_hash"],
                    "before_commit_id": prior["business_commit"], "after_commit_id": current,
                    "task_id": task_id, "run_id": run_id, "batch_id": batch_id,
                    "rows": rows, "created_at": now(),
                }
                digest = sha(payload)
                compressed = zlib.compress(canonical(payload))
                if self.coordinator is not None:
                    self.coordinator.check_locked(log, manifest, existing, extra_bytes=len(compressed))
                if lease:
                    lease.check(additional=3 * len(compressed) + 1024**2)
                log.execute("INSERT INTO transactions VALUES(?,?,'PREPARED',?,?,NULL)",
                            (payload["tx_id"], payload["sequence"], compressed, digest))
                failpoint("prepared")
                committed_head = payload_head(payload, digest)
                set_head(db, committed_head)
                if lease:
                    lease.check(additional=1024**2)
                db.commit()
                committed = True
                if lease:
                    lease.committed_head = committed_head
                failpoint("committed")
                self.receipt(log, payload["tx_id"], "COMMITTED")
                receipt_written = True
                failpoint("receipt")
            except BaseException as error:
                if db.in_transaction:
                    db.rollback()
                if committed and not receipt_written:
                    raise CommittedWithoutReceipt("BUSINESS_COMMIT_MUST_BE_RECONCILED") from error
                raise

    def restore(self, target: Path, *, sequence: int | None = None, commit_id: str | None = None,
                reverse: bool = False, expected_tip: dict | None = None,
                consume_archived_base: bool = False, failpoint=no_failpoint,
                max_target_bytes: int | None = None, capacity_probe=None) -> dict:
        """Restore an isolated copy using a tip witnessed by PRIMARY or an external receipt."""
        target = safe_path(target, file=False)
        if target.parent != self.root or not target.name.startswith("restore-") or target.suffix != ".sqlite3":
            raise RecoveryError("RESTORE_TARGET_NOT_ISOLATED")
        with epoch_lock(self.lock), connection(self.log) as log:
            manifest, entries, pending = self.verified_chain(log)
            if pending is not None:
                raise RecoveryError("RECONCILE_PREPARED_BEFORE_RESTORE")
            if consume_archived_base and (self.database.exists() or expected_tip is None):
                raise RecoveryError("CONSUMABLE_BASE_REQUIRES_ARCHIVED_RESTORE")
            if expected_tip is None:
                if not self.database.is_file():
                    raise RecoveryError("RESTORE_TIP_WITNESS_REQUIRED")
                with read_database(self.database) as working:
                    expected_tip = head(working)
            last = entries[-1][1] if entries else manifest["head"]
            if expected_tip != last:
                raise RecoveryError("JOURNAL_TIP_MISMATCH")
            checkpoints = [manifest["head"], *(state for _, state in entries)]
            if commit_id is not None:
                if sequence is not None:
                    raise RecoveryError("SELECT_ONE_RESTORE_TARGET")
                # Several registry or projection transactions can share a business Commit.
                # Commit lookup selects the first checkpoint that bears that Commit ID.
                sequence = next((state["sequence"] for state in checkpoints
                                 if state["business_commit"] == commit_id), None)
                if sequence is None:
                    raise RecoveryError("RESTORE_BUSINESS_COMMIT_UNKNOWN")
            if type(sequence) is not int or not 0 <= sequence <= len(entries):
                raise RecoveryError("RESTORE_SEQUENCE_UNKNOWN")
            seed = self.root / "restore-seed.json"
            seed_value = {"target_name": target.name, "baseline_id": manifest["baseline_id"],
                          "baseline_sha256": manifest["sha256"], "tip": last}
            if self.base.exists():
                if sha256_file(self.base) != manifest["sha256"]:
                    raise RecoveryError("BASELINE_HASH_MISMATCH")
            elif not (consume_archived_base and target.exists() and seed.exists() and read_json(seed) == seed_value):
                raise RecoveryError("BASELINE_OR_RESTORE_SEED_MISSING")
            if not target.exists():
                if reverse:
                    raise RecoveryError("REVERSE_REQUIRES_EXISTING_RESTORE")
                with read_database(self.base, immutable=True) as src:
                    if head(src) != manifest["head"]:
                        raise RecoveryError("BASELINE_IDENTITY_MISMATCH")
                    if not consume_archived_base:
                        with connection(target, new=True) as dest:
                            src.backup(dest)
                if consume_archived_base:
                    # Move the independently downloaded, verified copy. No second full file.
                    write_immutable(seed, seed_value)
                    self.base.rename(target)
            with connection(target) as db:
                if max_target_bytes is not None:
                    page_size = db.execute("PRAGMA page_size").fetchone()[0]
                    max_pages = max_target_bytes // page_size
                    if max_pages < db.execute("PRAGMA page_count").fetchone()[0]:
                        raise RecoveryError("RESTORE_TARGET_ALLOCATION_EXCEEDS_RESERVATION")
                    db.execute(f"PRAGMA main.max_page_count={max_pages}")
                db.execute("PRAGMA foreign_keys=OFF")
                db.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER, False)
                actual = head(db)
                index = actual["sequence"]
                if not 0 <= index < len(checkpoints) or actual != checkpoints[index]:
                    raise RecoveryError("RESTORED_HEAD_NOT_IN_CHAIN")
                if index > sequence and not reverse:
                    raise RecoveryError("EXPLICIT_REVERSE_REQUIRED")
                verify_boundary(db, (row for payload, _ in entries[:index] for row in payload["rows"]),
                                after=True)
                indices = range(index - 1, sequence - 1, -1) if index > sequence else range(index, sequence)
                for i in indices:
                    payload, successor = entries[i]
                    expected = checkpoints[i] if index > sequence else successor
                    db.execute("BEGIN IMMEDIATE")
                    try:
                        interrupted = []

                        def check_capacity():
                            try:
                                capacity_probe()
                            except Exception as error:
                                interrupted.append(error)
                                return 1
                            return 0

                        if capacity_probe is not None:
                            capacity_probe()
                            db.set_progress_handler(check_capacity, 10_000)
                        try:
                            replay_deltas(db, payload["rows"], reverse=index > sequence)
                        except sqlite3.OperationalError:
                            if interrupted:
                                raise interrupted[0] from None
                            raise
                        finally:
                            if capacity_probe is not None:
                                db.set_progress_handler(None, 0)
                        failpoint("restore-before-replay-commit")
                        set_head(db, expected)
                        if head(db) != expected:
                            raise RecoveryError("REPLAY_COMMIT_CHAIN_MISMATCH")
                        healthy(db, full=False)
                        db.commit()
                        failpoint("restore-after-replay-commit")
                    except BaseException:
                        db.rollback()
                        raise
                healthy(db, full=True)
                return {"status": "PASS", "head": head(db), "sequence": sequence,
                        "integrity": "PASS", "foreign_keys": "PASS"}


def inherited_operations(log: sqlite3.Connection) -> list[list]:
    exists = log.execute("SELECT 1 FROM main.sqlite_schema WHERE name='previous_operations' AND type='table'").fetchone()
    if not exists:
        return []
    return [list(row) for row in log.execute(
        "SELECT operation_key,tx_id,sequence FROM previous_operations ORDER BY operation_key"
    )]
