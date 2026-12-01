"""Approved additive DDL for an isolated recovery-cycle transition."""
from dataclasses import dataclass
import hashlib
import json
import re
import sqlite3
from time import monotonic

from .backup_sets import safe_path
from .storage_v5_changes import HEAD_TABLE, schema_hash, table_layout
from .storage_v5_epoch import RecoveryError


_IDENTIFIER = r'(?:[A-Za-z_][A-Za-z_0-9]*|"(?:""|[^"])+")'
_ADD_COLUMN = re.compile(
    rf"ALTER\s+TABLE\s+(?:main\s*\.\s*)?{_IDENTIFIER}\s+ADD\s+(?:COLUMN\s+)?{_IDENTIFIER}\s+",
    re.IGNORECASE,
)
_CREATE = re.compile(r"CREATE\s+(?:TABLE|(?:UNIQUE\s+)?INDEX)\s+", re.IGNORECASE)
_HASH = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class SchemaMigration:
    digest: str
    target_schema_hash: str
    statements: tuple[str, ...]

    @classmethod
    def load(cls, path, scope, expected_digest, target_schema_hash):
        path = safe_path(path)
        if not path.is_relative_to(scope):
            raise RecoveryError("V5_SCHEMA_MIGRATION_OUTSIDE_SCOPE")
        if not _HASH.fullmatch(expected_digest) or not _HASH.fullmatch(target_schema_hash):
            raise RecoveryError("V5_SCHEMA_MIGRATION_HASH_INVALID")
        with path.open("rb") as source:
            content = source.read(64 * 1024 + 1)
        if len(content) > 64 * 1024 or hashlib.sha256(content).hexdigest() != expected_digest:
            raise RecoveryError("V5_SCHEMA_MIGRATION_FILE_HASH_MISMATCH")
        statements = json.loads(content)
        if not isinstance(statements, list) or not 1 <= len(statements) <= 64 or not all(
            isinstance(statement, str) and statement.strip() for statement in statements
        ):
            raise RecoveryError("V5_SCHEMA_MIGRATION_STATEMENTS_INVALID")
        return cls(expected_digest, target_schema_hash, tuple(statement.strip() for statement in statements))


def _authorize(action, first, second, database, source):
    deny = sqlite3.SQLITE_DENY
    allow = sqlite3.SQLITE_OK
    protected = {HEAD_TABLE.casefold(), "commit_batches"}
    if source is not None:
        return deny
    first = (first or "").casefold()
    second = (second or "").casefold()
    if action == sqlite3.SQLITE_ALTER_TABLE:
        return allow if first == "main" and second not in protected and not second.startswith("sqlite_") else deny
    if action == sqlite3.SQLITE_FUNCTION:
        return allow if second in {"printf", "substr", "length"} else deny
    if database != "main":
        return deny
    if action in {sqlite3.SQLITE_READ, sqlite3.SQLITE_REINDEX}:
        return allow
    if action == sqlite3.SQLITE_CREATE_TABLE:
        return allow if first not in protected else deny
    if action == sqlite3.SQLITE_CREATE_INDEX:
        return allow if second not in protected else deny
    if action in {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE}:
        return allow if first in {"sqlite_master", "sqlite_schema"} else deny
    return deny


def apply_migration(db, migration: SchemaMigration, capacity_probe=None) -> None:
    if not db.in_transaction:
        raise RecoveryError("V5_SCHEMA_MIGRATION_TRANSACTION_REQUIRED")
    last = monotonic()
    failure = None

    def observe():
        nonlocal last, failure
        now = monotonic()
        if now - last >= 0.25:
            last = now
            try:
                capacity_probe()
            except Exception as error:
                failure = error
                return 1
        return 0

    if capacity_probe is not None:
        capacity_probe()
        db.set_progress_handler(observe, 10_000)
    try:
        for statement in migration.statements:
            if not (_ADD_COLUMN.match(statement) or _CREATE.match(statement)):
                raise RecoveryError("V5_SCHEMA_MIGRATION_DDL_NOT_ALLOWED")
            db.set_authorizer(_authorize)
            try:
                db.execute(statement)
            finally:
                db.set_authorizer(None)
        if capacity_probe is not None:
            capacity_probe()
    except sqlite3.Error as error:
        if failure is not None:
            raise failure from error
        raise
    finally:
        if capacity_probe is not None:
            db.set_progress_handler(None, 0)
    if schema_hash(db) != migration.target_schema_hash:
        raise RecoveryError("V5_SCHEMA_MIGRATION_TARGET_HASH_MISMATCH")
    table_layout(db)
