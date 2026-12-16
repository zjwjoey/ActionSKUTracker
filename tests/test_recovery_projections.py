"""Recovery projections must be rebuilt from the candidate commit."""
from __future__ import annotations

import csv

import openpyxl
import pytest

from action_tracker.database.production import CommitBundle, ProductionWriter
from action_tracker.operations.recovery_projections import rebuild_recovery_projections
from action_tracker.operations.storage_foundation import StorageError, sha256_file


def test_windows_rename_retry_and_persistent_denial_preserve_candidate(tmp_path, monkeypatch):
    from action_tracker.operations import recovery_projections as projections
    stage, final = tmp_path / 'stage', tmp_path / 'final'
    stage.mkdir()
    (stage / 'evidence').write_text('verified', encoding='utf8')
    rename = projections.os.rename
    attempts = []
    def delayed(source, target):
        attempts.append(1)
        if len(attempts) <= 2:
            exc = PermissionError('temporary Windows access denial')
            exc.winerror = 5
            raise exc
        rename(source, target)
    monkeypatch.setattr(projections.os, 'rename', delayed)
    monkeypatch.setattr(projections.time, 'sleep', lambda _: None)
    projections._publish_projection_directory(stage, final)
    assert len(attempts) == 3 and (final / 'evidence').read_text(encoding='utf8') == 'verified'
    stage.mkdir()
    def denied(source, target):
        exc = PermissionError('persistent Windows access denial')
        exc.winerror = 5
        raise exc
    monkeypatch.setattr(projections.os, 'rename', denied)
    other = tmp_path / 'other'
    with pytest.raises(PermissionError, match='persistent Windows'):
        projections._publish_projection_directory(stage, other)
    assert stage.is_dir() and not other.exists()


def test_rename_retry_refuses_a_target_created_during_wait(tmp_path, monkeypatch):
    from action_tracker.operations import recovery_projections as projections
    stage, final = tmp_path / 'stage', tmp_path / 'final'
    stage.mkdir()
    def denied(source, target):
        exc = PermissionError('busy')
        exc.winerror = 32
        raise exc
    monkeypatch.setattr(projections.os, 'rename', denied)
    monkeypatch.setattr(projections.time, 'sleep', lambda _: final.mkdir())
    with pytest.raises(StorageError, match='RECOVERY_PROJECTION_TARGET_EXISTS'):
        projections._publish_projection_directory(stage, final)
    assert stage.is_dir() and final.is_dir()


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
