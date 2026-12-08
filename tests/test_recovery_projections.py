"""Recovery projections must be rebuilt from the candidate commit."""
from __future__ import annotations

import csv

import openpyxl
import pytest

from action_tracker.database.production import CommitBundle, ProductionWriter
from action_tracker.operations.recovery_projections import rebuild_recovery_projections
from action_tracker.operations.storage_foundation import StorageError, sha256_file


def test_rebuild_projections_uses_candidate_head_and_bilingual_rows(tmp_path):
    candidate = tmp_path / "candidate.sqlite3"
    commit = ProductionWriter(candidate, role="PRIMARY").commit(CommitBundle(
        run_id="recovered-run",
        observation_date="2026-12-08",
        qa_state="PASS",
        current_products=({"sku": "1001", "canonical_id": "c1", "name_es": "=a literal title",
                           "status": "CURRENT", "current_price": 3.0},),
        localization_updates=(
            {"sku": "1001", "language": "es", "name": "=a literal title", "spec": "10 cm"},
        ),
        observations=({"run_id": "recovered-run", "sku": "1001", "observation_date": "2026-12-08",
                       "presence_state": "PRESENT", "observation_complete": True,
                       "listing_present": True, "absence_capable": True},),
        lifecycle_updates=({"sku": "1001", "current_status": "ACTIVE", "last_run_id": "recovered-run"},),
        price_events=({"canonical_id": "c1", "sku": "1001", "date": "2026-12-08",
                       "old_price": 2.0, "new_price": 3.0, "change_type": "PRICE_UP"},),
        event_events=({"canonical_id": "c1", "sku": "1001", "date": "2026-12-08",
                       "event_type": "PRICE_UP", "old_value": "2", "new_value": "3"},),
        review_rows=({"sku": "1001", "issue_type": "DATA_INCONSISTENCY", "evidence": "fixture"},),
    ))
    with pytest.raises(StorageError, match="RECOVERY_PROJECTION_HEAD_CHANGED"):
        rebuild_recovery_projections(candidate, "wrong")
    receipt = rebuild_recovery_projections(candidate, commit)
    output = candidate.with_name("candidate.projections")
    assert receipt["output_dir"] == str(output)
    for name, digest in receipt["sha256"].items():
        assert sha256_file(output / name) == digest
    master = openpyxl.load_workbook(output / "Action_Master.xlsx", read_only=True)
    try:
        for name in ("01_SKU_ZH_CURRENT", "02_SKU_ES_CURRENT"):
            rows = master[name].iter_rows()
            header, row = next(rows), next(rows)
            columns = [cell.value for cell in header]
            assert row[columns.index("SKU")].value == "1001"
            title = row[columns.index("西班牙语品名")]
            assert title.value == "=a literal title"
            assert title.data_type == "s"
        assert list(master["03_PRICE_HISTORY"].values)[1][3:5] == (2, 3)
        assert list(master["04_EVENT_HISTORY"].values)[1][3] == "PRICE_UP"
        assert list(master["06_REVIEW_QUEUE"].values)[1][1] == "1001"
    finally:
        master.close()
    with (output / "known_skus.csv").open(encoding="utf-8-sig", newline="") as stream:
        assert [row["official_sku"] for row in csv.DictReader(stream)] == ["1001"]
    with pytest.raises(StorageError, match="RECOVERY_PROJECTION_TARGET_EXISTS"):
        rebuild_recovery_projections(candidate, commit)
