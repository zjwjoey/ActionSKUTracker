"""Template 1 编排：历史 Presence union + 今日 ES/ZH 两张清单。"""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import json
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

import openpyxl

from .dictionary_join import load_dictionary_context
from .repair import ExportRepairEngine
from .history import HistoryExportError, HistorySourceStat, PresenceHistory, build_presence_rows, load_presence_history
from .service import (
    ExportValidationError,
    ExportSource,
    PREVIEW,
    PRODUCTION_RELEASE,
    export_output_path,
    validate_preview_destination,
    validate_production_release,
    _json_digest,
    build_es_rows,
    build_final_zh_projection,
    canonical_export_rows_hash,
    resolve_formal_source,
    validate_output_rows,
    validate_source_records,
    validate_spanish_source_fields,
    validate_zh_rows_against_source,
    _clean_delivery_notes,
    _resolve_image_eligibility,
    _commit_id_for_run,
    _export_repair_allowed_tokens,
    _publish_export_bundle,
)
from .template1 import CATALOG_HEADERS, HISTORY_HEADERS, TEMPLATE1_VERSION, verify_template1_xlsx, write_template1_xlsx


def _attach_file_current_observation(history: PresenceHistory, source: ExportSource) -> PresenceHistory:
    """Add Template 1's today column with evidence independent of weekly catalogs."""
    date = source.export_date
    if source.kind != "FILE_CURRENT" or not history.strict_weekly or date in history.dates:
        return history
    if source.directory is None:
        raise HistoryExportError("TEMPLATE1_CURRENT_OBSERVATION_MISSING")
    path = source.directory / "products_normalized.csv"
    report = json.loads((source.directory / "run_report.json").read_text(encoding="utf-8"))
    with path.open(encoding="utf-8-sig", newline="") as file:
        observed = [str(row.get("sku") or "").strip() for row in csv.DictReader(file)]
    ids = set(observed)
    proof_counts = ("today_sku", "sitemap_sku_count", "listing_sku_count", "both_sources_count")
    if (not ids or "" in ids or len(ids) != len(observed) or ids != {str(row.get("sku") or "") for row in source.records}
            or report.get("qa_state") != "PASS" or report.get("observation_complete") is not True
            or report.get("presence_mode") != "FULL" or report.get("presence_access_state") != "NORMAL"
            or any(report.get(key) != len(ids) for key in proof_counts)):
        raise HistoryExportError(f"TEMPLATE1_CURRENT_OBSERVATION_INCOMPLETE: {date}")
    presence = {sku: {**cells, date: int(sku in ids)} for sku, cells in history.presence_by_sku.items()}
    for sku in ids - history.excluded_skus - presence.keys():
        presence[sku] = {date: 1}
    stat = HistorySourceStat(date, str(path), len(ids), len(ids), 0, True, True, True, "A",
                             f"FILE_DAILY_CURRENT:{source.presence_source_commit_id}")
    return replace(history, dates=tuple(sorted((*history.dates, date))), presence_by_sku=presence,
                   source_stats=tuple(sorted((*history.source_stats, stat), key=lambda source_stat: source_stat.date)))


def export_template1(
    cfg: dict[str, Any], *, export_date: str, run_id: str | None = None,
    with_images: bool = False, selection_id: str | None = None,
    research_release: bool = False,
) -> dict[str, Any]:
    """生成 Template 1 三表工作簿。

    带图模式只在“今日中文清单”嵌入本地 250×250 白底衍生图；
    历史上下架矩阵和今日西班牙语清单保持无图，避免重复资产和体积膨胀。
    """
    try:
        from .profiles import load_profile
        profile = load_profile(cfg, language="es", no_images=True)
        source = resolve_formal_source(cfg, export_date=export_date, requested_run_id=run_id, profile=profile)
        artifact_source_commit_id = source.source_commit_id or _commit_id_for_run(_database_path(cfg), source.run_id)
        if selection_id and research_release and source.kind == "FILE_CURRENT":
            raise ExportValidationError("FILE_STRICT_RELEASE_REQUIRES_FULL_CATALOG")
        history = load_presence_history({**cfg, "history_observation_end_date": export_date})
        historical_skus = set(history.presence_by_sku)
        history = _attach_file_current_observation(history, source)
        records = [r for r in source.records if str(r.get("sku") or "") not in history.excluded_skus]
        selection_source_commit_id = None
        if selection_id:
            from ..extraction.selections import SelectionService
            from ..extraction.file_lists import FileLists
            selection = (FileLists(cfg, "selection") if source.kind == "FILE_CURRENT" else SelectionService(_database_path(cfg))).get(selection_id)
            if not selection: raise ExportValidationError(f"SELECTION_NOT_FOUND: {selection_id}")
            members = set(selection["members"]); source_skus = {str(r.get("sku") or "") for r in records}
            missing = sorted(members - source_skus)
            if missing: raise ExportValidationError(f"SELECTION_MEMBER_NOT_IN_FORMAL_SOURCE: {','.join(missing[:10])}")
            records = [r for r in records if str(r.get("sku") or "") in members]
            selection_source_commit_id = selection.get("source_commit_id")
        validate_source_records(records, export_date=export_date)
        validate_spanish_source_fields(records)
        es_rows = build_es_rows(records)
        es_rows, es_note_cleanup = _clean_delivery_notes(cfg, es_rows, language="es", business=research_release)
        template_source = ExportSource(
            export_date=source.export_date, run_id=source.run_id, kind=source.kind,
            records=tuple(records), source_master_file_hash=source.source_master_file_hash,
            directory=source.directory, source_commit_id=source.source_commit_id,
            presence_source_commit_id=source.presence_source_commit_id,
        )
        mode = PRODUCTION_RELEASE if research_release else PREVIEW
        final_zh = build_final_zh_projection(cfg, template_source, release_mode=mode)
        zh_rows = [dict(row) for row in final_zh.rows]
        fallback_counts = final_zh.fallback_counts
        repair_report = final_zh.repair_report
        repair_audit = final_zh.repair_audit
        dictionary = load_dictionary_context(cfg) if source.kind != "SQLITE_CURRENT" else None
        validate_zh_rows_against_source(zh_rows, records)
        validate_output_rows(es_rows)
        validate_output_rows(zh_rows)
        release_audit = validate_production_release(cfg, template_source, zh_rows) if research_release else None
        if research_release and not bool(repair_audit.get("release_ready")):
            raise ExportValidationError(
                "TEMPLATE1_EXPORT_REPAIR_GATE_FAILED:"
                f"p0={repair_audit.get('p0_findings', 0)};"
                f"affected_fields={repair_audit.get('blocking_affected_fields', 0)};"
                f"unresolved={repair_audit.get('unresolved_blocking_count', 0)};"
                f"field_pass_rate={repair_audit.get('field_pass_rate', 0):.4f}"
            )
        history_rows = build_presence_rows(
            history, export_date=export_date, current_records=records,
            zh_rows=zh_rows, dictionary=dictionary,
        )
    except (ExportValidationError, HistoryExportError, ValueError) as exc:
        if isinstance(exc, ExportValidationError):
            raise
        raise ExportValidationError(str(exc)) from exc

    if selection_id and source.kind == "FILE_CURRENT":
        history_rows = [r for r in history_rows if r["编号"] in members]
    current_skus = {str(row.get("编号") or "").strip() for row in es_rows}
    if {str(row.get("编号") or "").strip() for row in zh_rows} != current_skus:
        raise ExportValidationError("TEMPLATE1_ES_ZH_SKU_SET_MISMATCH")
    presence_ones = {row["编号"] for row in history_rows if row.get(export_date) == 1}
    if presence_ones != current_skus:
        raise ExportValidationError("TEMPLATE1_PRESENCE_SET_MISMATCH")

    date_compact = export_date.replace("-", "")
    suffix = "带图" if with_images else "不带图"
    name = f"{date_compact}Action商品全量_三表版_{suffix}.xlsx"
    if selection_id: name = name.replace(".xlsx", f"_Selection_{selection_id}.xlsx")
    output = export_output_path(cfg, name, mode)
    temporary = output.with_name(f".{output.stem}.{uuid.uuid4().hex}.preview.xlsx")
    image_root = None
    if with_images:
        image_cfg = cfg.get("images") or {}
        raw_root = image_cfg.get("derivative_root")
        image_base = Path((cfg.get("paths") or {}).get("images") or Path(cfg["project_root"]) / "runtime" / "images")
        image_root = Path(str(raw_root)) if raw_root else image_base / "derivatives"
        if not image_root.is_absolute():
            image_root = Path(cfg["project_root"]) / image_root
        image_root = image_root / "excel_250"
        image_eligibility = _resolve_image_eligibility(cfg, records, image_root)
    else:
        image_eligibility = None
    image_stats = write_template1_xlsx(
        temporary, history_rows=history_rows,
        history_dates=history.dates + ((export_date,) if export_date not in history.dates else ()),
        es_rows=es_rows, zh_rows=zh_rows,
        image_root=image_root, embed_zh_images=with_images, image_eligibility=image_eligibility,
    )
    try:
        verification = verify_template1_xlsx(
            temporary, export_date=export_date, current_skus=current_skus,
            expect_images=with_images, expected_image_count=image_stats["embedded_count"],
        )
        published_zh_rows_hash = _template1_zh_rows_hash(temporary)
        if published_zh_rows_hash != final_zh.rows_hash:
            raise ExportValidationError("PUBLISHED_ROWS_DIFFER_FROM_AUDITED_ROWS")
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise

    manifest_path = output.with_suffix(".manifest.json")
    repair_report_path = output.with_suffix(".repair-report.json")
    manifest = {
        "template_id": "action_full_template_1",
        "template_version": 4 if history.strict_weekly else TEMPLATE1_VERSION,
        "history_fixed_headers": list(HISTORY_HEADERS),
        "delivery_note_cleanup": {"es": es_note_cleanup, "zh": final_zh.delivery_note_cleanup},
        "release_mode": mode.casefold(),
        "output_file": output.name,
        "output_sha256": hashlib.sha256(temporary.read_bytes()).hexdigest(),
        "strict_release_audit": release_audit,
        "repair_report_digest": _json_digest(repair_report.as_dict()),
        "export_date": export_date,
        "run_id": source.run_id,
        "source_kind": source.kind,
        "source_hash": _hash_records(records),
        "history_union_sku_count": len(history_rows),
        "current_valid_sku_count": len(current_skus),
        "new_sku_count": sum(1 for row in history_rows if row.get(export_date) == 1 and row["编号"] not in historical_skus),
        "presence_one_count": len(presence_ones),
        "es_sku_count": len(es_rows),
        "zh_sku_count": len(zh_rows),
        "es_zh_sku_set_equal": True,
        "zh_image_embedded_count": image_stats["embedded_count"],
        "zh_image_missing_count": image_stats["missing_count"],
        "missing_image_skus": sorted(image_stats.get("missing_skus", [])),
        "with_images": with_images,
        "selection_id": selection_id,
        "selection_source_commit_id": selection_source_commit_id,
        "artifact_source_commit_id": artifact_source_commit_id,
        "presence_source_commit_id": source.presence_source_commit_id,
        "image_profile": "excel_250_white_v1" if with_images else None,
        "dictionary_fallback_counts": fallback_counts,
        "history_source_stats": [stat.__dict__ for stat in history.source_stats],
        "history_seed_path": history.seed_path,
        "history_seed_row_count": history.seed_row_count,
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "validation_results": {"history": "PASS", "cross_sheet": "PASS", "workbook": "PASS"},
        "export_repair": {
            "engine_version": ExportRepairEngine.VERSION,
            "audit_findings": int(repair_audit.get("audit_findings") or 0),
            "affected_fields": int(repair_audit.get("affected_fields") or 0),
            "affected_skus": int(repair_audit.get("affected_skus") or 0),
            "field_pass_rate": float(repair_audit.get("field_pass_rate") or 0),
            "p0_findings": int(repair_audit.get("p0_findings") or 0),
            "unresolved_blocking_count": int(repair_audit.get("unresolved_blocking_count") or 0),
            "release_ready": bool(repair_audit.get("release_ready")),
            "repair_count": len(repair_report.events),
            "repair_report": repair_report_path.name,
            "audited_zh_rows_hash": final_zh.rows_hash,
            "published_zh_rows_hash": published_zh_rows_hash,
        },
    }
    try:
        if mode == PREVIEW:
            validate_preview_destination(output)
        _publish_export_bundle(
            temporary, output, manifest_path, manifest,
            repair_report_path=repair_report_path, repair_report=repair_report.as_dict(),
        )
    finally:
        if temporary.exists():
            temporary.unlink()
    if selection_id:
        from ..delivery.artifacts import ArtifactService
        from ..extraction.file_lists import FileArtifacts
        (FileArtifacts(cfg) if source.kind == "FILE_CURRENT" else ArtifactService(_database_path(cfg))).record(
            artifact_id=f"artifact_{uuid.uuid4().hex}",
            artifact_type="TEMPLATE1_XLSX", file_path=output, row_count=len(current_skus), selection_id=selection_id,
            language="multi", image_profile="excel_250_white_v1" if with_images else None,
            source_commit_id=artifact_source_commit_id, selection_source_commit_id=selection_source_commit_id,
            manifest_path=manifest_path,
        )
    return {
        "output": str(output), "manifest": str(manifest_path), "run_id": source.run_id,
        "sku_count": len(current_skus), "history_sku_count": len(history_rows),
        "profile": "action_full_template_1", "with_images": with_images,
        "image_embedded_count": image_stats["embedded_count"],
        "image_missing_count": image_stats["missing_count"],
        "selection_id": selection_id,
        "repair_report": str(repair_report_path),
        "repair_audit": repair_audit,
    }


def _hash_records(records: list[dict[str, Any]]) -> str:
    payload = json.dumps(sorted(records, key=lambda row: str(row.get("sku") or "")), ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _template1_zh_rows_hash(path: Path) -> str:
    workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = workbook["今日中文清单"]
        headers = [str(cell.value or "") for cell in sheet[1]]
        rows = [
            {header: values[index] for index, header in enumerate(headers)}
            for values in sheet.iter_rows(min_row=2, values_only=True)
        ]
        return canonical_export_rows_hash(rows)
    finally:
        workbook.close()


def _database_path(cfg: dict[str, Any]) -> Path:
    from ..database.integration import database_path
    return database_path(cfg)


def _compact_date(value: str) -> str:
    return f"{value[2:4]}.{value[5:7]}.{value[8:10]}"
