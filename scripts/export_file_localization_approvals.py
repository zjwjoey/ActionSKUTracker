"""One-time read-only export of field approvals for the file pipeline."""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path

from action_tracker.database.repository import _read_field_provenance
from action_tracker.localization.release_gate import APPROVED_REVIEW_STATUSES, PROVENANCE_FIELDS


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    record = collect_approvals(args.source)
    payload = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    with args.output.open("xb") as dest:
        dest.write(payload)
    print(json.dumps({"source_commit_id": record["source_commit_id"], "sku_count": len(record["records"]),
                      "sha256": hashlib.sha256(payload).hexdigest()}))


def collect_approvals(source: Path) -> dict:
    with sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        role = db.execute("SELECT value FROM schema_metadata WHERE key='database_role'").fetchone()
        if role != ("PRIMARY",):
            raise ValueError("FILE_LOCALIZATION_MIGRATION_REQUIRES_PRIMARY")
        source_commit = db.execute("SELECT commit_id FROM commit_batches WHERE status='COMMITTED' "
                                   "ORDER BY committed_at DESC,commit_id DESC LIMIT 1").fetchone()
        if not source_commit:
            raise ValueError("FILE_LOCALIZATION_MIGRATION_REQUIRES_COMMIT")
        records = {str(sku): {"zh_source_hash": h, "fields": {}} for sku, h in db.execute(
            "SELECT p.official_sku,z.source_hash FROM products p JOIN product_localizations z "
            "ON p.official_sku=z.official_sku WHERE p.status='CURRENT' AND z.language='zh'"
        )}
        for sku, canonical, value, origin, review, source_hash, _, applied, approver, approved_at, freshness in _read_field_provenance(db):
            if (str(sku) not in records or canonical not in PROVENANCE_FIELDS.values()
                    or review not in APPROVED_REVIEW_STATUSES or not source_hash):
                continue
            records[str(sku)]["fields"][canonical] = {
                "target": value, "source": origin, "source_hash": source_hash, "review_status": review,
                "freshness_status": freshness, "applied_commit_id": applied,
                "approved_by": approver, "approved_at": approved_at,
            }
    return {"contract": "ACTION_FILE_LOCALIZATION_APPROVALS_V1", "source_commit_id": source_commit[0],
            "records": records}


if __name__ == "__main__":
    main()
