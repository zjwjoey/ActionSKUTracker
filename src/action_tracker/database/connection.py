from __future__ import annotations
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from ..operations.storage_v5_changes import HEAD_TABLE


_v5_scope = ContextVar("storage_v5_write_scope", default=None)


def recovery_managed(db):
    return db.execute(
        "SELECT 1 FROM main.sqlite_schema WHERE type='table' AND name=?", (HEAD_TABLE,)
    ).fetchone() is not None


def active_recovery_epoch(path: Path):
    scope = _v5_scope.get()
    if scope and Path(path).resolve() == scope[0].database.resolve():
        return scope[0]
    return None


def active_recovery_task_id(path: Path) -> str | None:
    return _v5_scope.get()[1] if active_recovery_epoch(path) is not None else None


def read_authorizer(action, first, second, database, source):
    from ..operations.storage_v5_epoch import is_read_pragma

    if action in {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_RECURSIVE,
                  sqlite3.SQLITE_TRANSACTION}:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION and second != "load_extension":
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_PRAGMA and is_read_pragma(first, second):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


@contextmanager
def bind_recovery_epoch(epoch, *, task_id: str):
    """Explicit isolated caller binding. Legacy/unowned paths cannot opt in implicitly."""
    if not isinstance(task_id, str) or not task_id or _v5_scope.get() is not None:
        raise ValueError("RECOVERY_TASK_SCOPE_INVALID")
    token = _v5_scope.set((epoch, task_id))
    try:
        if getattr(epoch, "coordinator", None) is not None:
            epoch.coordinator.startup()
        yield
    finally:
        _v5_scope.reset(token)


@contextmanager
def write_transaction(path: Path, *, operation: str, run_id: str, batch_id: str,
                      validate_replay: bool = False):
    scope = _v5_scope.get()
    if scope is not None:
        epoch, task_id = scope
        if Path(path).resolve() == epoch.database.resolve():
            from ..operations.storage_v5_epoch import TransactionAlreadyCommitted

            entered = False
            try:
                with epoch.transaction(task_id=task_id, run_id=run_id, batch_id=f"{operation}:{batch_id}") as db:
                    entered = True
                    db.row_factory = sqlite3.Row
                    yield db
            except TransactionAlreadyCommitted:
                if entered or not validate_replay:
                    raise
                # Existing business resume gates can inspect committed state.
                with connect(path) as db:
                    yield db
            return
    with connect(path) as db:
        if recovery_managed(db):
            raise RuntimeError("RECOVERY_WRITE_CONTEXT_REQUIRED")
        db.execute("BEGIN IMMEDIATE")
        yield db


@contextmanager
def connect(path: Path):
    """Open a SQLite connection with deterministic commit and close semantics.

    ``sqlite3.Connection``'s context manager commits/rolls back but does not
    close the connection.  That leaked WAL handles on Windows and prevented
    atomic replacement of staged cutover databases.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        managed = recovery_managed(conn)
    except BaseException:
        conn.close()
        raise
    if managed:
        conn.close()
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 10000")
        if managed:
            conn.execute("PRAGMA query_only = ON")
            conn.set_authorizer(read_authorizer)
        else:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = FULL")
        yield conn
    except Exception:
        conn.rollback()
        raise
    else:
        conn.commit()
    finally:
        conn.close()
