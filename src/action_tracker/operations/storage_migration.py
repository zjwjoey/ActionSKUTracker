"""Authorize SQLite ledger initialization against a verified, current rollback copy."""
from __future__ import annotations

from pathlib import Path

from ..database.connection import connect
from ..database.storage_ledger import initialize_storage_ledger, schema_fingerprint
from .backup_manager import _json
from .storage_foundation import (
    StorageError, database_identity, read_database, rehearse_restore, storage_lock,
)


def _preflight(db, rollback_identity: dict, rollback_schema: str, expected_head: str) -> dict:
    active = database_identity(db)
    if active != rollback_identity or active["commit_id"] != expected_head:
        raise StorageError("MIGRATION_ROLLBACK_HEAD_OR_IDENTITY_MISMATCH")
    if schema_fingerprint(db) != rollback_schema:
        raise StorageError("MIGRATION_ROLLBACK_SCHEMA_MISMATCH")
    if active["metadata"].get("storage_ledger_baseline"):
        raise StorageError("MIGRATION_STORAGE_ALREADY_INITIALIZED")
    return active


def prepare_storage_migration(*, source: Path, rollback: Path, state: Path, scratch: Path,
                              expected_head: str, initialize: bool = False) -> dict:
    source = source.resolve(strict=True)
    rollback = rollback.resolve(strict=True)
    scratch = scratch.resolve()
    if source.samefile(rollback) or source.is_relative_to(scratch) or rollback.is_relative_to(scratch):
        raise StorageError("MIGRATION_RESTORE_PATH_NOT_INDEPENDENT")
    manifest = _json(Path(str(rollback) + ".asset.json"))
    if (manifest.get("contract") != "BACKUP_ASSET_V1" or manifest.get("source") != str(source) or
            manifest.get("commit_id") != expected_head or manifest.get("integrity") != "PASS" or
            manifest.get("foreign_keys") != "PASS" or manifest.get("database_role") != "PRIMARY"):
        raise StorageError("MIGRATION_ROLLBACK_RECEIPT_INVALID")

    with read_database(rollback, immutable=True) as snapshot:
        identity = database_identity(snapshot)
        schema = schema_fingerprint(snapshot)
    with read_database(source) as active:
        _preflight(active, identity, schema, expected_head)

    if not initialize:
        return {"status": "PREVIEW_ONLY", "head": expected_head,
                "rollback": str(rollback), "schema_hash": schema}

    with storage_lock(state, run_id="sqlite-backup-v1-migration"):
        restore = rehearse_restore(rollback, manifest, scratch)
        with connect(source) as active:
            active.execute("BEGIN IMMEDIATE")
            _preflight(active, identity, schema, expected_head)
            database_id = initialize_storage_ledger(active)
            new_schema = schema_fingerprint(active)
    return {"status": "INITIALIZED", "head": expected_head, "database_id": database_id,
            "previous_schema_hash": schema, "schema_hash": new_schema,
            "rollback_restore": restore, "initial_backup_required": True}
