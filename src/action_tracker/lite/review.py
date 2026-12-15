"""Small transaction primitives for the isolated six-table design."""
from datetime import datetime, timezone
from contextlib import contextmanager
from pathlib import Path
import json
import sqlite3

from action_tracker.services.hashing import localization_field_source_hashes


@contextmanager
def transaction(path):
    db = sqlite3.connect(Path(path).resolve().as_uri()+"?mode=rw",uri=True,timeout=10)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys=ON")
        if db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
            raise ValueError("WAL_REQUIRED")
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield db
    finally:
        db.close()


def _source(db, sku, field):
    row = db.execute("SELECT * FROM products WHERE official_sku=?", (sku,)).fetchone()
    if not row:
        raise ValueError("UNKNOWN_SKU")
    key = {"description":"desc"}.get(field,field)+"_es"
    if key not in row.keys() or not (row[key] or "").strip():
        raise ValueError("NO_SOURCE")
    digest = localization_field_source_hashes(dict(row))[field]
    if json.loads(row["source_hashes"])[field] != digest:
        raise ValueError("FIELD_HASH_MISMATCH")
    return digest


def propose(db, sku, field, value):
    digest = _source(db, sku, field)
    if not value.strip() or value.lstrip().startswith("="):
        raise ValueError("BAD_TARGET")
    found = db.execute("SELECT status,zh FROM translations WHERE official_sku=? AND field=? AND source_hash=?",
                       (sku,field,digest)).fetchone()
    if found and found["status"]=="APPROVED":
        if found["zh"] != value:
            raise ValueError("ALREADY_APPROVED")
        return digest
    db.execute("""INSERT INTO translations(official_sku,field,source_hash,zh,status) VALUES(?,?,?,?,'REVIEW')
               ON CONFLICT(official_sku,field,source_hash) DO UPDATE SET zh=excluded.zh,
               status='REVIEW',approved_by=NULL,approved_at=NULL,reason=NULL""",(sku,field,digest,value))
    return digest


def approve(db, sku, field, source_hash, value, reviewer):
    """Only for an explicit review decision over the exact displayed pair."""
    if not reviewer.strip() or _source(db,sku,field)!=source_hash:
        raise ValueError("APPROVAL_NOT_BOUND")
    result=db.execute("""UPDATE translations SET status='APPROVED', approved_by=?, approved_at=?,reason=NULL
                     WHERE official_sku=? AND field=? AND source_hash=? AND zh=? AND status='REVIEW'""",
                     (reviewer.strip(),datetime.now(timezone.utc).isoformat(),sku,field,source_hash,value))
    if result.rowcount != 1:
        raise ValueError("DECISION_TARGET_CHANGED")


def change_source(db, sku, field, value):
    """A new source expires only this field. An older approval is never silently reactivated."""
    row = dict(db.execute("SELECT * FROM products WHERE official_sku=?", (sku,)).fetchone())
    key = {"description":"desc"}.get(field,field)+"_es"
    if field not in localization_field_source_hashes(row):
        raise ValueError("INVALID_FIELD")
    row[key] = value
    hashes = localization_field_source_hashes(row)
    db.execute(f"UPDATE products SET {key}=?,source_hashes=? WHERE official_sku=?",
               (value,json.dumps(hashes,separators=(",",":")),sku))
    db.execute("""UPDATE translations SET status='STALE',reason='SOURCE_CHANGED'
               WHERE official_sku=? AND field=? AND source_hash<>? AND status<>'STALE'""",
               (sku,field,hashes[field]))
