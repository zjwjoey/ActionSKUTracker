"""Capture and restore the registry inputs of a committed delegated Apply."""
from __future__ import annotations

from ..database.connection import connect
from .storage_foundation import StorageError


_KEYS = {
    "translation_source_versions": "source_version_id",
    "translation_units": "unit_id",
    "translation_revisions": "revision_id",
    "translation_qa_findings": "finding_id",
    "translation_revision_events": "event_id",
}
_RECONCILABLE = {
    "translation_units": {"status", "freshness_status", "updated_at"},
    "translation_revisions": {"review_status", "approved_by", "approved_at"},
}


def capture_delegated_registry(db, revision_ids: list[str]) -> dict:
    snapshot: dict[str, dict] = {table: {} for table in _KEYS}
    for revision_id in sorted(set(revision_ids)):
        revision = db.execute("SELECT * FROM translation_revisions WHERE revision_id=?",
                              (revision_id,)).fetchone()
        if revision is None:
            raise StorageError("RECOVERY_REGISTRY_REVISION_MISSING")
        unit = db.execute("SELECT * FROM translation_units WHERE unit_id=?",
                          (revision["unit_id"],)).fetchone()
        if unit is None:
            raise StorageError("RECOVERY_REGISTRY_UNIT_MISSING")
        source = db.execute("SELECT * FROM translation_source_versions WHERE source_version_id=?",
                            (unit["source_version_id"],)).fetchone()
        if source is None:
            raise StorageError("RECOVERY_REGISTRY_SOURCE_MISSING")
        for table, row in (
            ("translation_source_versions", source),
            ("translation_units", unit),
            ("translation_revisions", revision),
        ):
            snapshot[table][row[_KEYS[table]]] = dict(row)
        for table in ("translation_qa_findings", "translation_revision_events"):
            for row in db.execute(f"SELECT * FROM {table} WHERE revision_id=? ORDER BY rowid", (revision_id,)):
                snapshot[table][row[_KEYS[table]]] = dict(row)
    return {table: list(rows.values()) for table, rows in snapshot.items()}


def restore_exact_row(db, table: str, row: dict) -> None:
    # The table comes from the internal allowlist and columns from the
    # verified candidate schema. Do not use staged names as SQL identifiers.
    if table not in {*_KEYS, "localization_patches", "localization_patch_events"}:
        raise StorageError("RECOVERY_TABLE_NOT_ALLOWED")
    names = [col[1] for col in db.execute(f"PRAGMA table_info({table})")]
    if set(names) != set(row):
        raise StorageError("RECOVERY_ROW_SCHEMA_MISMATCH")
    columns = ",".join('"' + name.replace('"', '""') + '"' for name in names)
    placeholders = ",".join("?" for _ in names)
    db.execute(f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", tuple(row[name] for name in names))


def restore_delegated_registry(target, snapshot: dict) -> None:
    if set(snapshot or {}) != set(_KEYS) or not snapshot["translation_revisions"]:
        raise StorageError("RECOVERY_DELEGATED_REGISTRY_EVIDENCE_MISSING")
    with connect(target) as db:
        db.execute("BEGIN IMMEDIATE")
        for table, key in _KEYS.items():
            mutable = _RECONCILABLE.get(table, set())
            for wanted in snapshot[table]:
                current = db.execute(f"SELECT * FROM {table} WHERE {key}=?", (wanted[key],)).fetchone()
                if current is None:
                    restore_exact_row(db, table, wanted)
                    continue
                existing = dict(current)
                if set(existing) != set(wanted) or any(existing[col] != wanted[col] for col in wanted.keys() - mutable):
                    raise StorageError("RECOVERY_DELEGATED_REGISTRY_ROW_CONFLICT")
                if existing == wanted:
                    continue
                if (table == "translation_revisions" and
                        (wanted["review_status"] != "APPROVED" or
                         existing["review_status"] in {"APPROVED", "REJECTED", "SUPERSEDED", "STALE"})):
                    raise StorageError("RECOVERY_DELEGATED_APPROVAL_STATE_CONFLICT")
                cols = sorted(mutable)
                db.execute(f"UPDATE {table} SET " + ",".join(f"{col}=?" for col in cols) + f" WHERE {key}=?",
                           tuple(wanted[col] for col in cols) + (wanted[key],))
