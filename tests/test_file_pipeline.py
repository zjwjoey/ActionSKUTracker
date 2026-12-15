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


@pytest.mark.parametrize("compact", [False, True])
def test_approved_file_patch_is_atomic_and_replay_safe(file_cfg, monkeypatch, compact):
    from action_tracker.operations.file_delta import master_source
    file_cfg["file_pipeline"]["compact_revisions"] = compact
    from types import SimpleNamespace
    from action_tracker.excel.reader import load_current
    from action_tracker.exporting.difference_whitelist import value_hash
    from action_tracker.localization.contracts import POLICY_VERSION
    from action_tracker.operations import file_localization, file_release
    from action_tracker.services.hashing import localization_field_source_hash

    # File-only approval and replay must work with no SQLite adapter installed.
    import builtins
    real_import = builtins.__import__

    def guard_import(name, *args, **kwargs):
        if name in {"lite", "lite.store", "action_tracker.lite", "action_tracker.lite.store"}:
            raise AssertionError("file-only approval imported the SQLite adapter")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guard_import)
    initial_path = file_cfg["paths"]["master"]
    wb = openpyxl.load_workbook(initial_path)
    ws = wb["01_SKU_ZH_CURRENT"]
    ws["B1"], ws["B2"] = "中文品名", "水杯"
    ws = wb["02_SKU_ES_CURRENT"]
    ws["B1"], ws["B2"] = "西班牙语品名", "Vaso"
    wb.save(initial_path)
    wb.close()
    _result(monkeypatch, passed=True)
    run = file_pipeline.run_file_daily(file_cfg, business_date="2026-12-13")["run_id"]
    prior, snapshot, manifest = file_pipeline.read_current(file_cfg)
    pointer = file_pipeline._root(file_cfg) / "current.json"
    original_pointer = file_pipeline._json(pointer)
    file_cfg["paths"]["dictionary_baseline"] = file_cfg["project_root"] / "dictionary"
    file_cfg["file_pipeline"]["localization_apply_enabled"] = True
    monkeypatch.setattr(file_localization, "load_dictionary_context", lambda cfg: None)
    monkeypatch.setattr(file_localization, "review_collection", lambda *a, **k: (SimpleNamespace(state="COLLECTION_OK"), []))
    qa = {"overall_ready": False, "findings": [{"code": "NUMERIC_ADDED"}], "canonical_findings": []}
    monkeypatch.setattr(file_localization, "field_qa", lambda *args: qa)
    row = load_current(prior / "Action_Master.xlsx")["1234567"]
    patch = {"contract": "ACTION_FILE_LOCALIZATION_PATCH_V1", "run_id": run, "policy_version": POLICY_VERSION,
             "approval_mode": "OWNER_AUTHORIZED_PROXY", "approval_evidence": "local isolated test",
             "approved_by": "agent:fixture", "base_manifest_sha256": file_pipeline._digest(prior / "commit.json"),
             "fields": [{"sku": "1234567", "field": "name", "target": "杯子", "decision": "CORRECTED", "risk": "LOW",
                         "review_note": "same source concept", "before_sha256": value_hash("水杯"),
                         "target_sha256": value_hash("杯子"), "source_hash": localization_field_source_hash(row, "name")}]}
    patch["fields"][0]["semantic_review"] = {
        "reviewer": "agent:fixture", "sku": "1234567", "field": "name", "basis": "Vaso means 杯子.",
        "verdict": "MEANING_MATCH", "conflict": False, "evidence_sufficient": True,
        "source_hash": localization_field_source_hash(row, "name"),
        "context_hash": file_localization.localization_source_hash(row), "target_sha256": value_hash("杯子"),
    }
    path = file_cfg["project_root"] / "patch.json"
    file_pipeline._write_json(path, patch)
    args = dict(run_id=run, approval_path=path, approval_sha256=file_pipeline._digest(path))
    with pytest.raises(ValueError, match="NUMERIC_ADDED"):
        file_localization.apply_file_localization(file_cfg, **args)
    assert file_pipeline.read_current(file_cfg)[0] == prior
    qa.update(overall_ready=True, canonical_status="NOT_REQUIRED")
    assert file_localization.apply_file_localization(file_cfg, **args)["fields_written"] == 1
    current, same_snapshot, changed_manifest = file_pipeline.read_current(file_cfg)
    assert same_snapshot == snapshot and manifest["snapshot_files"] == changed_manifest["snapshot_files"]
    assert load_current(prior / "Action_Master.xlsx")["1234567"]["name_zh"] == "水杯"
    new = load_current(master_source(current, changed_manifest))["1234567"]
    assert (current / "master.delta").exists() == compact
    assert (current / "Action_Master.xlsx").exists() != compact
    assert new["name_zh"] == "杯子"
    proven, = file_release.bind_approved_translations(file_cfg, (new,), generation=current)
    assert proven["zh_field_provenance"]["name"]["review_status"] == "APPROVED"
    assert file_localization.apply_file_localization(file_cfg, **args)["status"] == "ALREADY_APPLIED"
    file_pipeline._write_json(pointer, original_pointer)
    assert file_localization.apply_file_localization(file_cfg, **args)["status"] == "APPLIED"
    assert file_pipeline.read_current(file_cfg)[0] == current
    if compact:
        delta = current / "master.delta"
        saved = delta.read_bytes()
        delta.write_bytes(saved[:-9])
        with pytest.raises(ValueError):
            file_pipeline.read_current(file_cfg)
        delta.write_bytes(saved)
        file_pipeline.run_file_daily(file_cfg, business_date="2026-12-14")
        next_base = file_pipeline.read_current(file_cfg)[0]
        assert load_current(next_base / "Action_Master.xlsx")["1234567"]["name_zh"] == "杯子"


def test_title_repair_preserves_standalone_size_and_does_not_restore_brand_fragment():
    from action_tracker.exporting.repair_rules import repair_title_with_context

    assert repair_title_with_context("蛋白饮料", "Bebida proteica XXL Nutrition") == "蛋白饮料"
    assert repair_title_with_context("运动衫", "Sudadera XXL") == "运动衫｜XXL"


def test_source_damage_recovery_requires_exact_confirmed_listing_spec():
    from action_tracker.operations.file_localization import _verified_spec_recovery

    row = {"product_url": "https://www.action.com/es-es/p/3219920/juego-de-sellos-de-cera-avec/", "spec_es": "6 uds."}
    observed = {**row, "_listing_evidence_confidence": "COMMITTED_HASH_BOUND",
                "_listing_evidence_hash": "bound-row", "_canonical_confirmation_pending": []}
    proof = {"field": "spec", "source_recovery": {"kind": "COMMITTED_OFFICIAL_LISTING_SPEC", "listing_evidence_hash": "bound-row",
                                                   "official_url": row["product_url"], "source_value": "6 uds."}}
    assert _verified_spec_recovery(proof, row, observed)
    assert not _verified_spec_recovery({**proof, "field": "details"}, row, observed)
    assert not _verified_spec_recovery(proof, row, {**observed, "spec_es": "5 uds."})
    assert not _verified_spec_recovery(proof, row, {**observed, "_listing_evidence_hash": "another-row"})
    assert not _verified_spec_recovery(proof, row, {**observed, "_canonical_confirmation_pending": ["spec_es"]})


def test_bamboo_microfiber_alias_is_source_context_specific():
    from action_tracker.localization.qa import _semantic_aliases

    assert "竹纤维" in _semantic_aliases("bambú", "Bayeta de microfibra de bambú Spargo", "竹制")
    assert "竹纤维" not in _semantic_aliases("bambú", "Bayeta de microfibra de bambú con mango de bambú", "竹制")
    assert "竹纤维" not in _semantic_aliases("bambú", "Bandeja de bambú", "竹制")


def test_file_template_current_observation_does_not_change_weekly_history(tmp_path):
    from action_tracker.exporting.history import HistoryExportError, HistorySourceStat, PresenceHistory, build_presence_rows
    from action_tracker.exporting.service import ExportSource
    from action_tracker.exporting.template1_service import _attach_file_current_observation

    monday, today = "2026-12-07", "2026-12-13"
    stat = HistorySourceStat(monday, "weekly.xlsx", 2, 2, 0, True, True, True, "A", "COMPLETE")
    history = PresenceHistory((monday,), {"1": {monday: 1}, "2": {monday: 1}}, {}, {}, (stat,), None, 0, strict_weekly=True)
    source = ExportSource(today, "live-run", "FILE_CURRENT", ({"sku": "2"}, {"sku": "3"}), None,
                          directory=tmp_path, presence_source_commit_id="live-run")
    (tmp_path / "products_normalized.csv").write_text("sku\n2\n3\n", encoding="utf-8")
    report = dict(today_sku=2, sitemap_sku_count=2, listing_sku_count=2, both_sources_count=2, qa_state="PASS",
                  observation_complete=True, presence_mode="FULL", presence_access_state="NORMAL")
    report_path = tmp_path / "run_report.json"
    file_pipeline._write_json(report_path, report)
    result = _attach_file_current_observation(history, source)
    rows = {row["编号"]: row for row in build_presence_rows(result, export_date=today, current_records=list(source.records))}
    assert (rows["1"][today], rows["2"][today], rows["3"][today], rows["3"][monday]) == (0, 1, 1, 0)
    assert history.dates == (monday,) and today not in history.presence_by_sku["1"]
    file_pipeline._write_json(report_path, {**report, "both_sources_count": 1})
    with pytest.raises(HistoryExportError, match="TEMPLATE1_CURRENT_OBSERVATION_INCOMPLETE"):
        _attach_file_current_observation(history, source)
