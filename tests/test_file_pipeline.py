from pathlib import Path
import json

import openpyxl
import pytest

from action_tracker.operations import file_pipeline


def _master(path, es_sku="1234567", zh_sku="1234567"):
    book = openpyxl.Workbook()
    book.remove(book.active)
    book.create_sheet("01_SKU_ZH_CURRENT").append(["SKU"])
    book["01_SKU_ZH_CURRENT"].append([zh_sku])
    book.create_sheet("02_SKU_ES_CURRENT").append(["SKU"])
    book["02_SKU_ES_CURRENT"].append([es_sku])
    book.save(path)


@pytest.fixture
def file_cfg(tmp_path):
    settings = {
        "project_root": tmp_path,
        "file_pipeline": {"enabled": True},
        "storage": {"mode": "EXCEL_PRIMARY"},
        "sqlite_backup_v1": {"enabled": False},
        "browser": {"profile_dir": tmp_path / "browser"},
        "paths": {"master": tmp_path / "master.xlsx", "state": tmp_path / "state",
                  "snapshots": tmp_path / "snapshots"},
    }
    _master(settings["paths"]["master"])
    settings["paths"]["state"].mkdir()
    for name in ("known_skus.csv", "offline_skus.csv"):
        (settings["paths"]["state"] / name).write_text("sku\n1234567\n", encoding="utf-8")
    return settings


def _result(monkeypatch, *, passed):
    from action_tracker.orchestrator import daily

    calls = []

    def collect(cfg, **kwargs):
        calls.append(kwargs)
        assert kwargs["dry_run"] is False
        assert kwargs["fetch_details"] is True
        assert kwargs["_skip_lock"] is True
        run = kwargs["workflow_run_id"]
        date = kwargs["business_date"]
        directory = cfg["paths"]["snapshots"] / date / run
        directory.mkdir(parents=True)
        qa = {"state": "PASS" if passed else "BLOCKED", "passed": passed}
        status = "FULL_COMMIT" if passed else "COLLECTION_BLOCKED"
        report = {"run_id": run, "dry_run": False, "commit_status": status, "today_sku": 1}
        (directory / "run_report.json").write_text(json.dumps(report), encoding="utf-8")
        (directory / "qa_report.json").write_text(json.dumps(qa), encoding="utf-8")
        (directory / "products_normalized.csv").write_text("sku\n1234567\n", encoding="utf-8")
        (directory / "sku_delta.csv").write_text("sku,status\n1234567,ACTIVE\n", encoding="utf-8")
        return {"qa": qa, "commit_status": status, "snapshot_dir": str(directory), "run_report": report}

    from types import SimpleNamespace
    from action_tracker.operations import file_collection_quality

    monkeypatch.setattr(daily, "run_daily", collect)
    monkeypatch.setattr(file_collection_quality, "review_collection",
                        lambda *args, **kwargs: (SimpleNamespace(state="COLLECTION_OK"), []))
    return calls


def test_blocked_collection_never_updates_pointer(file_cfg, monkeypatch):
    _result(monkeypatch, passed=False)
    owner = file_cfg["paths"]["master"]
    original = owner.read_bytes()
    result = file_pipeline.run_file_daily(file_cfg, business_date="2026-12-13")
    assert result["state"] == "BLOCKED"
    assert owner.read_bytes() == original
    assert not (file_cfg["paths"]["state"] / "daily-run.lock").exists()
    with pytest.raises(FileNotFoundError):
        file_pipeline.read_current(file_cfg)


def test_file_commit_is_single_per_business_day_and_tamper_fails(file_cfg, monkeypatch):
    calls = _result(monkeypatch, passed=True)
    result = file_pipeline.run_file_daily(file_cfg, business_date="2026-12-13")
    assert result["state"] == "SUCCESS"
    stage, snapshot, manifest = file_pipeline.read_current(file_cfg)
    assert manifest["run_id"] == result["run_id"]
    assert "sku_delta.csv" in manifest["snapshot_files"]
    assert stage / "Action_Master.xlsx" != file_cfg["paths"]["master"]
    assert file_pipeline.run_file_daily(file_cfg, business_date="2026-12-13")["state"] == "ALREADY_COMMITTED"
    assert len(calls) == 1
    (snapshot / "qa_report.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="FILE_PIPELINE_FILE_CHANGED"):
        file_pipeline.read_current(file_cfg)


def test_file_commit_blocks_bilingual_sku_mismatch(file_cfg, monkeypatch):
    _master(file_cfg["paths"]["master"], zh_sku="2345678")
    _result(monkeypatch, passed=True)
    with pytest.raises(ValueError, match="FILE_PIPELINE_MASTER_SKU_PARITY_FAILED"):
        file_pipeline.run_file_daily(file_cfg, business_date="2026-12-13")
    with pytest.raises(FileNotFoundError):
        file_pipeline.read_current(file_cfg)


def test_file_approval_requires_matching_source_and_current_target(file_cfg):
    from action_tracker.operations.file_release import bind_approved_translations
    from action_tracker.services.hashing import localization_field_source_hash, localization_source_hash

    row = {"sku": "1234567", "name_es": "Tijeras de cocina", "name_zh": "厨房剪刀"}
    path = file_cfg["project_root"] / "config" / "file_approved_localizations.json"
    path.parent.mkdir()
    path.write_text(json.dumps({
        "contract": "ACTION_FILE_LOCALIZATION_APPROVALS_V1",
        "records": {"1234567": {
            "zh_source_hash": localization_source_hash(row),
            "fields": {"name": {"target": row["name_zh"], "review_status": "APPROVED",
                                "source_hash": localization_field_source_hash(row, "name")}},
        }},
    }), encoding="utf-8")
    file_cfg["file_pipeline"]["approved_localizations_sha256"] = file_pipeline._digest(path)
    assert bind_approved_translations(file_cfg, (row,))[0]["zh_field_provenance"]["name"]["review_status"] == "APPROVED"
    changed_target = {**row, "name_zh": "裁纸刀"}
    changed_source = {**row, "name_es": "Cuchillo"}
    for record in (changed_target, changed_source):
        assert bind_approved_translations(file_cfg, (record,))[0]["zh_field_provenance"] == {}
    path.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="FILE_LOCALIZATION_APPROVALS_HASH_MISMATCH"):
        bind_approved_translations(file_cfg, (row,))


def test_historical_collection_decline_blocks_file_publication(file_cfg, monkeypatch):
    from types import SimpleNamespace
    from action_tracker.operations import file_collection_quality

    _result(monkeypatch, passed=True)
    monkeypatch.setattr(file_collection_quality, "review_collection",
                        lambda *args, **kwargs: (SimpleNamespace(state="COLLECTION_BLOCKED"), []))
    result = file_pipeline.run_file_daily(file_cfg, business_date="2026-12-13")
    assert result["commit_status"] == "FILE_COLLECTION_QUALITY_BLOCKED"
    with pytest.raises(FileNotFoundError):
        file_pipeline.read_current(file_cfg)


def test_catalog_resolves_only_current_file_commit(file_cfg, monkeypatch):
    from types import SimpleNamespace
    from action_tracker.exporting import service

    _result(monkeypatch, passed=True)
    result = file_pipeline.run_file_daily(file_cfg, business_date="2026-12-13")

    def unexpected_db(*args, **kwargs):
        pytest.fail("File export source touched the database path")

    monkeypatch.setattr(service, "_database_path", unexpected_db)
    profile = SimpleNamespace(source_policy={"allowed_qa_states": ["PASS"]})
    source = service.resolve_formal_source(file_cfg, export_date="2026-12-13",
                                           requested_run_id=result["run_id"], profile=profile)
    assert source.kind == "FILE_CURRENT"
    assert source.source_commit_id == result["run_id"]
    assert [row["sku"] for row in source.records] == ["1234567"]
    with pytest.raises(service.ExportValidationError, match="FILE_EXPORT_SOURCE_NOT_CURRENT"):
        service.resolve_formal_source(file_cfg, export_date="2026-12-12",
                                      requested_run_id=None, profile=profile)


def test_file_extraction_filters_and_paginates_current_evidence(monkeypatch):
    from types import SimpleNamespace
    from action_tracker.extraction import file_current
    from action_tracker.extraction.contracts import ExtractionQuery

    records = ({"sku": "2", "name_es": "Vaso", "current_price": 2},
               {"sku": "1", "name_es": "Vaso pequeño", "current_price": 2},
               {"sku": "3", "name_es": "Vaso", "current_price": 5},
               {"sku": "4", "name_es": "Cuchillo", "current_price": 5})
    monkeypatch.setattr(file_current, "read_current", lambda _: (None, None, {"date": "2026-12-13", "run_id": "run"}))
    monkeypatch.setattr(file_current, "load_profile", lambda *args, **kwargs: None)
    monkeypatch.setattr(file_current, "resolve_formal_source",
                        lambda *args, **kwargs: SimpleNamespace(records=records, source_commit_id="run"))
    result = file_current.extract_file_current({}, ExtractionQuery(keyword="VASO", sort="current_price",
                                                                  descending=True, limit=2))
    assert result.matched_count == 3 and result.pagination["has_more"]
    assert [row["official_sku"] for row in result.items] == ["3", "1"]
    assert result.source_commit_id == "run"
    with pytest.raises(ValueError, match="FILE_EXTRACTION_EVIDENCE_UNAVAILABLE:has_image"):
        file_current.extract_file_current({}, ExtractionQuery(has_image=False))
