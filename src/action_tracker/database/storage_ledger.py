"""Transaction-bound identities and backup coverage for approved business batches."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid

from ..operations.storage_foundation import StorageError, database_identity


LEDGER_COLUMNS = (
    "commit_sequence", "batch_id", "payload_hash", "source_type", "base_commit_id",
    "commit_id", "schema_hash", "committed_at", "replayability", "evidence_hash",
)
DIGEST = re.compile(r"[a-f0-9]{64}")


def schema_fingerprint(db: sqlite3.Connection) -> str:
    rows = db.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY type,name"
    )
    digest = hashlib.sha256()
    for row in rows:
        digest.update(json.dumps(tuple(row), ensure_ascii=False).encode("utf-8") + b"\n")
    return digest.hexdigest()


def initialize_storage_ledger(db: sqlite3.Connection) -> str:
    """Explicit migration. The caller controls the transaction and the file."""
    if not db.in_transaction:
        raise StorageError("STORAGE_LEDGER_TRANSACTION_REQUIRED")
    identity = database_identity(db)
    metadata = identity["metadata"]
    if metadata.get("database_role") != "PRIMARY" or not identity["commit_id"]:
        raise StorageError("STORAGE_LEDGER_BASELINE_INVALID")
    from ..data_quality.schema import ensure_data_quality_schema_in_connection
    ensure_data_quality_schema_in_connection(db)
    db.execute("CREATE TABLE IF NOT EXISTS storage_commit_ledger ("
               "commit_sequence INTEGER PRIMARY KEY CHECK(commit_sequence > 0),"
               "batch_id TEXT NOT NULL UNIQUE, payload_hash TEXT NOT NULL,"
               "source_type TEXT NOT NULL, base_commit_id TEXT NOT NULL,"
               "commit_id TEXT NOT NULL UNIQUE REFERENCES commit_batches(commit_id),"
               "schema_hash TEXT NOT NULL, committed_at TEXT NOT NULL,"
               "replayability TEXT NOT NULL, evidence_hash TEXT NOT NULL)")
    for key, value in (("database_id", uuid.uuid4().hex),
                       ("storage_ledger_baseline", identity["commit_id"])):
        db.execute("INSERT OR IGNORE INTO schema_metadata(key,value) VALUES (?,?)", (key, value))
    return db.execute("SELECT value FROM schema_metadata WHERE key='database_id'").fetchone()[0]


def existing_batch(db: sqlite3.Connection, batch_id: str, payload_hash: str) -> str | None:
    if not db.in_transaction:
        raise StorageError("STORAGE_LEDGER_TRANSACTION_REQUIRED")
    row = db.execute(
        "SELECT payload_hash,commit_id FROM storage_commit_ledger WHERE batch_id=?", (batch_id,)
    ).fetchone()
    if row is None:
        return None
    if row[0] != payload_hash:
        raise StorageError("STORAGE_BATCH_PAYLOAD_CONFLICT")
    return row[1]


def record_storage_commit(db: sqlite3.Connection, *, batch_id: str, payload_hash: str,
                          source_type: str, base_commit_id: str, commit_id: str,
                          schema_hash: str, evidence_hash: str, replayability: str) -> int:
    if not all(DIGEST.fullmatch(value) for value in (payload_hash, schema_hash, evidence_hash)):
        raise StorageError("STORAGE_BATCH_DIGEST_INVALID")
    if not batch_id or not source_type or not replayability:
        raise StorageError("STORAGE_BATCH_IDENTITY_INVALID")
    if existing_batch(db, batch_id, payload_hash) is not None:
        raise StorageError("STORAGE_BATCH_ALREADY_COMMITTED")
    row = db.execute("SELECT base_commit_id,committed_at,status FROM commit_batches "
                     "WHERE commit_id=?", (commit_id,)).fetchone()
    if row is None or row[0] != base_commit_id or row[2] != "COMMITTED" or not row[1]:
        raise StorageError("STORAGE_BUSINESS_COMMIT_MISSING")
    previous = db.execute("SELECT commit_sequence,commit_id FROM storage_commit_ledger "
                          "ORDER BY commit_sequence DESC LIMIT 1").fetchone()
    baseline = db.execute("SELECT value FROM schema_metadata "
                          "WHERE key='storage_ledger_baseline'").fetchone()
    if baseline is None or (previous[1] if previous else baseline[0]) != base_commit_id:
        raise StorageError("STORAGE_COMMIT_CHAIN_GAP")
    sequence = previous[0] + 1 if previous else 1
    db.execute("INSERT INTO storage_commit_ledger VALUES (?,?,?,?,?,?,?,?,?,?)",
               (sequence, batch_id, payload_hash, source_type, base_commit_id, commit_id,
                schema_hash, row[1], replayability, evidence_hash))
    return sequence


def backup_coverage(db: sqlite3.Connection, latest_commit_id: str) -> dict:
    """Verify the actual chain and digest every ledger row in the snapshot."""
    baseline = db.execute("SELECT value FROM schema_metadata "
                          "WHERE key='storage_ledger_baseline'").fetchone()
    if baseline is None:
        raise StorageError("STORAGE_LEDGER_BASELINE_MISSING")
    previous = baseline[0]
    if db.execute("SELECT 1 FROM commit_batches WHERE commit_id=? AND status='COMMITTED'",
                  (previous,)).fetchone() is None:
        raise StorageError("STORAGE_LEDGER_BASELINE_INVALID")
    coverage = {}
    digest = hashlib.sha256()
    rows = db.execute("SELECT " + ",".join(f"l.{key}" for key in LEDGER_COLUMNS) +
                      ",b.base_commit_id,b.status,b.committed_at "
                      "FROM storage_commit_ledger l LEFT JOIN commit_batches b USING(commit_id) "
                      "ORDER BY l.commit_sequence")
    for number, row in enumerate(rows, 1):
        fields = tuple(row)
        sequence, batch_id, payload_hash, _, parent, commit_id = fields[:6]
        if (sequence != number or parent != previous or fields[10:] != (parent, "COMMITTED", fields[7])
                or not all(isinstance(fields[i], str) and DIGEST.fullmatch(fields[i])
                           for i in (2, 6, 9))):
            raise StorageError("STORAGE_COMMIT_CHAIN_INVALID")
        digest.update(json.dumps(fields[:10], ensure_ascii=False).encode("utf-8") + b"\n")
        coverage[batch_id] = payload_hash
        previous = commit_id
    if previous != latest_commit_id:
        raise StorageError("STORAGE_COMMIT_NOT_RECORDED")
    return {"commit_sequence": len(coverage), "batch_count": len(coverage),
            "batch_ledger_hash": digest.hexdigest(), "covered_batches": coverage}
