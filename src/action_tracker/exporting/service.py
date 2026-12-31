"""正式商品清单导出服务：只读来源、严格验证、生成 Excel 与 manifest。"""
from __future__ import annotations

import csv
import datetime as dt
import html
import hashlib
import json
import math
import os
import re
import shutil
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse

import openpyxl
from PIL import Image, UnidentifiedImageError

from ..excel.reader import load_current
from ..services.normalization import parse_bool_zh, parse_price
from ..services.spanish_details import project_spanish_details, spanish_source_findings
from .dictionary_join import (
    DictionaryJoinError,
    build_zh_rows,
    build_zh_rows_from_localized_source,
    load_dictionary_context,
    unresolved_brand_ids_for_records,
)
from .repair import ExportRepairEngine, default_overrides_path
from .repair_report import ExportRepairReport, RepairEvent, audit_repaired_rows
from .repair_rules import OMIT_INVALID_SUBSTANCE_RULE, has_exact_invalid_substance, omit_exact_invalid_substance
from .excel_writer import write_catalog_xlsx
from .profiles import ExportProfile, ExportProfileError, load_profile, annotated_profile


class ExportValidationError(ValueError):
    """正式导出来源或记录不满足冻结契约。"""


PREVIEW = "PREVIEW"
PRODUCTION_RELEASE = "PRODUCTION_RELEASE"
ANNOTATED_RELEASE = "ANNOTATED_RELEASE"
_HASHED_ZH_COLUMNS = ("编号", "标题", "分类1", "分类2", "规格", "单价", "描述", "产品详情", "折后价", "原价", "图片链接", "商品链接")


def export_output_path(cfg: dict[str, Any], filename: str, mode: str) -> Path:
    """Preview has a dedicated namespace; existing unknown bundles are protected."""
    mode = _release_mode(mode)
    root = Path(cfg["paths"]["exports"]).resolve()
    directory = root / "preview" if mode == PREVIEW else root / "annotated" if mode == ANNOTATED_RELEASE else root
    if directory.resolve() != directory:
        raise ExportValidationError("EXPORT_DIRECTORY_ALIAS_FORBIDDEN")
    output = directory / filename
    if output.name != filename or output.resolve().parent != directory:
        raise ExportValidationError("EXPORT_PATH_OUTSIDE_PUBLICATION_DIRECTORY")
    if mode == PREVIEW:
        validate_preview_destination(output)
    return output


def validate_preview_destination(output: Path) -> None:
    paths = (output, output.with_suffix(".manifest.json"), output.with_suffix(".repair-report.json"))
    if not any(path.exists() or path.is_symlink() for path in paths):
        return
    try:
        manifest = json.loads(paths[1].read_text(encoding="utf-8"))
        trusted = (
            not any(path.is_symlink() for path in paths)
            and manifest.get("release_mode") == "preview"
            and manifest.get("output_file") == output.name
            and output.is_file()
            and manifest.get("output_sha256") == hashlib.sha256(output.read_bytes()).hexdigest()
        )
        if paths[2].exists():
            repair = json.loads(paths[2].read_text(encoding="utf-8"))
            trusted = trusted and manifest.get("repair_report_digest") == _json_digest(repair)
        elif manifest.get("repair_report_digest"):
            trusted = False
    except (OSError, ValueError, TypeError, AttributeError):
        trusted = False
    if not trusted:
        raise ExportValidationError("PREVIEW_EXISTING_ARTIFACT_UNTRUSTED")


def _json_digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def validate_production_release(cfg: dict[str, Any], source: "ExportSource", rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The same complete strict gate for catalog and Template 1 publication."""
    if source.kind not in {"SQLITE_CURRENT", "FILE_CURRENT"}:
        raise ExportValidationError("PRODUCTION_RELEASE_REQUIRES_SQLITE_CURRENT")
    validate_spanish_source_fields(source.records)
    validate_zh_rows_against_source(rows, source.records)
    if [str(row.get('编号') or '') for row in rows] != [str(row.get('编号') or '') for row in build_es_rows(source.records)]:
        raise ExportValidationError('RESEARCH_RELEASE_ES_ZH_ORDER_MISMATCH')
    release, master_quality = _research_release_result(cfg, source, rows)
    if not release.ok:
        raise ExportValidationError(f"RESEARCH_RELEASE_GATE_FAILED:{','.join(release.issues[:8])}")
    return {"status": "PASS", "es_audit": "PASS", "zh_audit": "PASS", "parity": "PASS", "master_quality": master_quality}


def _research_release_result(cfg: dict[str, Any], source: "ExportSource", rows: list[dict[str, Any]]):
    """Return the unchanged strict result, also retained by annotated delivery."""
    from ..localization.release_gate import audit_research_release, load_allowed_tokens, load_explicit_exceptions
    from ..data_quality.master_gate import audit_master_quality
    try:
        if source.kind == "FILE_CURRENT":
            from ..operations.file_release import audit_file_master
            master_quality = audit_file_master(cfg, source.records, run_id=source.run_id,
                                             source_commit_id=source.source_commit_id or source.run_id)
        else:
            master_quality = audit_master_quality(_database_path(cfg)).as_dict()
    except Exception as exc:
        raise ExportValidationError(f"MASTER_QUALITY_GATE_ERROR:{type(exc).__name__}") from exc
    release = audit_research_release(
        source.records, expected_skus={str(r.get("sku") or "") for r in source.records},
        exported_rows=rows,
        allowed_tokens=load_allowed_tokens(Path(cfg["project_root"]) / "data" / "dictionary"),
        explicit_exceptions=load_explicit_exceptions(Path(cfg["project_root"]) / "config" / "research_release_exceptions.json"),
        master_quality=master_quality,
    )
    return release, master_quality


def _export_repair_allowed_tokens(dictionary: Any) -> set[str]:
    """Return the reviewed display-token allowlist used by repair and audit."""
    from ..dictionary import is_confirmed_brand_record
    from ..localization.release_gate import load_allowed_tokens

    tokens = set(load_allowed_tokens(Path(dictionary.directory)))
    for row in dictionary.brand_by_id.values():
        if not is_confirmed_brand_record(row):
            continue
        for value in (row.get("canonical_name"), row.get("brand_id")):
            if value:
                tokens.add(str(value).strip())
        aliases = str(row.get("aliases_es") or "")
        tokens.update(piece.strip() for piece in re.split(r"[,;|]", aliases) if piece.strip())
    return tokens


def _database_path(cfg: dict[str, Any]) -> Path:
    from ..database.integration import database_path
    return database_path(cfg)


@dataclass(frozen=True)
class ExportSource:
    export_date: str
    run_id: str
    kind: str
    records: tuple[dict[str, Any], ...]
    source_master_file_hash: str | None
    directory: Path | None = None
    source_commit_id: str | None = None
    presence_source_commit_id: str | None = None


@dataclass(frozen=True)
class FinalZhProjection:
    """The sole auditable/publishable Chinese row identity for an export."""
    rows: tuple[dict[str, Any], ...]
    fallback_counts: dict[str, int]
    dictionary_hash: str | None
    unresolved_brand_ids: tuple[str, ...]
    allowed_tokens: frozenset[str]
    repair_report: ExportRepairReport
    repair_audit: dict[str, Any]
    rows_hash: str
    delivery_note_cleanup: dict[str, Any] | None = None


def _clean_delivery_notes(cfg, rows, *, language, report=None, business=False):
    """Explicit delivery-only policy shared by Catalog and Template1."""
    from .repair_rules import DELIVERY_NOTE_RULE_VERSION, clean_review_notes
    from .repair_report import RepairEvent
    enabled = (cfg.get("export_delivery") or {}).get("remove_review_notes", False)
    if not isinstance(enabled, bool):
        raise ExportValidationError("DELIVERY_NOTE_POLICY_MUST_BE_BOOLEAN")
    if not enabled and not business:
        return rows, None
    output = [dict(row) for row in rows]; changes = []
    columns = ("备注",) if language == "es" or not enabled else ("备注", "标题", "分类1", "分类2", "规格", "描述", "产品详情")
    for row in output:
        for column in columns:
            before = row.get(column)
            after = clean_review_notes(before, remarks=column == "备注", language=language)
            if business and column == "备注":
                after = clean_review_notes(after, remarks=True, language="es" if language == "zh" else "zh")
            if before == after:
                continue
            row[column] = after
            change = {"sku": str(row.get("编号") or ""), "column": column, "before": before, "after": after}
            changes.append(change)
            if report is not None:
                report.events.append(RepairEvent(sku=change["sku"], field=column, source_field="delivery_note",
                    source=before, source_hash=hashlib.sha256(str(before).encode()).hexdigest(),
                    before=before, after=after, rule="DELIVERY_REVIEW_NOTE_CLEANUP", rule_version=DELIVERY_NOTE_RULE_VERSION))
    return output, {"policy": "EXPLICIT_DELIVERY_REVIEW_NOTE_CLEANUP_V1", "changed_cells": len(changes),
                    "changes": changes, "does_not_waive_qa_or_approval": True}


def build_final_zh_projection(
    cfg: dict[str, Any], source: ExportSource, *, release_mode: str = PREVIEW,
) -> FinalZhProjection:
    """Build, finalize and audit final Chinese rows exactly once.

    Every consumer, including Workflow V2 and Template1, must consume this
    projection rather than reconstructing a second Chinese row set.
    """
    mode = _release_mode(release_mode)
    if mode == ANNOTATED_RELEASE and (cfg.get("export_delivery") or {}).get("remove_review_notes", False):
        raise ExportValidationError("ANNOTATED_DELIVERY_REQUIRES_REVIEW_NOTES")
    report = ExportRepairReport(run_id=source.run_id, rule_version=ExportRepairEngine.VERSION)
    dictionary_hash: str | None = None
    unresolved_brand_ids: list[str] = []
    dictionary = None
    allowed_tokens: set[str] = set()
    try:
        if (cfg.get("paths") or {}).get("dictionary_baseline"):
            dictionary = load_dictionary_context(cfg)
            dictionary_hash = dictionary.content_hash
            allowed_tokens = _export_repair_allowed_tokens(dictionary)
        if source.kind in {"SQLITE_CURRENT", "FILE_CURRENT"}:
            rows, fallbacks = build_zh_rows_from_localized_source(
                source.records, category_context=dictionary, repair_report=report,
                repair_overrides_path=Path(cfg.get("export_repair_overrides_path") or default_overrides_path(Path(cfg["project_root"]))),
            )
        else:
            if dictionary is None:
                raise ExportValidationError("FORMAL_DICTIONARY_MISSING")
            records = source.records
            if source.kind in {"FORMAL_SNAPSHOT", "MASTER_CURRENT"}:
                records, _ = _reuse_source_bound_localizations(cfg, source.records)
            rows, fallbacks = build_zh_rows(
                records, dictionary, repair_report=report,
                repair_overrides_path=Path(cfg.get("export_repair_overrides_path") or default_overrides_path(Path(cfg["project_root"]))),
            )
            unresolved_brand_ids = unresolved_brand_ids_for_records(source.records, dictionary)
    except DictionaryJoinError as exc:
        raise ExportValidationError(str(exc)) from exc
    rows, note_cleanup = _clean_delivery_notes(cfg, rows, language="zh", report=report, business=mode == PRODUCTION_RELEASE)
    if mode != ANNOTATED_RELEASE:
        detail_sources = {str(record["sku"]): record.get("details_es") for record in source.records}
        for row in rows:
            sku = str(row["编号"])
            source_detail = detail_sources[sku]
            before = row["产品详情"]
            after = omit_exact_invalid_substance(before, source_detail)
            if before != after:
                row["产品详情"] = after
                report.events.append(RepairEvent(
                    sku=sku, field="details_zh", source_field="details_es", source=source_detail,
                    source_hash=hashlib.sha256(source_detail.encode("utf-8")).hexdigest(),
                    before=before, after=after, rule=OMIT_INVALID_SUBSTANCE_RULE, rule_version="1",
                ))
    validate_zh_rows_against_source(rows, source.records)
    validate_output_rows(rows)
    # Finalize can discover empty targets. It must run before the audit and
    # release-ready calculation, otherwise a later blocker can be missed.
    report.finalize(
        source.records, rows, source_hash=canonical_source_hash(source.records),
        sku_set_hash=_sku_set_hash(str(row["编号"]) for row in rows),
    )
    from .difference_whitelist import whitelist_from_config
    audit = audit_repaired_rows(source.records, rows, allowed_tokens=allowed_tokens,
                               difference_whitelist=whitelist_from_config(cfg),
                               omit_invalid_substance=mode != ANNOTATED_RELEASE,
                               category_mapping={key: str(value.get('cat1_zh') or '')
                                   for key, value in dictionary.category_by_cat1.items()} if dictionary else None)
    report.set_audit(audit)
    audit = dict(report.audit)
    rows_hash = canonical_export_rows_hash(rows)
    if mode == PRODUCTION_RELEASE:
        if source.kind not in {"SQLITE_CURRENT", "FILE_CURRENT"}:
            raise ExportValidationError("PRODUCTION_RELEASE_REQUIRES_SQLITE_CURRENT")
        if not bool(audit.get("release_ready")):
            raise ExportValidationError(
                "EXPORT_REPAIR_GATE_FAILED:"
                f"p0={audit.get('p0_findings', 0)};"
                f"affected_fields={audit.get('blocking_affected_fields', 0)};"
                f"unresolved={audit.get('unresolved_blocking_count', 0)}"
            )
    return FinalZhProjection(
        rows=tuple(rows), fallback_counts=dict(fallbacks), dictionary_hash=dictionary_hash,
        unresolved_brand_ids=tuple(unresolved_brand_ids), allowed_tokens=frozenset(allowed_tokens),
        repair_report=report, repair_audit=audit, rows_hash=rows_hash, delivery_note_cleanup=note_cleanup,
    )


_SOURCE_HASH_FIELDS = (
    "sku", "canonical_id", "name_es", "cat1_es", "cat2_es", "spec_es", "current_price",
    "original_price", "unit_price", "desc_es", "details_es", "product_url", "image_url",
    "is_new_badge", "promotion", "sustainable", "discount", "raw_tags", "status",
    "first_seen", "last_seen",
)
_CJK_RE = re.compile(r"[\u3400-\u9fff]")


def export_catalog(
    cfg: dict[str, Any], *, language: str, export_date: str, no_images: bool,
    run_id: str | None = None, selection_id: str | None = None,
    research_release: bool = False, release_mode: str = PREVIEW,
    annotation_plan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Publish with the shared writer lock for explicit annotated delivery."""
    options = dict(language=language, export_date=export_date, no_images=no_images,
                   run_id=run_id, selection_id=selection_id, research_release=research_release,
                   release_mode=release_mode, annotation_plan=annotation_plan)
    mode = PRODUCTION_RELEASE if research_release else _release_mode(release_mode)
    if mode != ANNOTATED_RELEASE:
        return _export_catalog_impl(cfg, **options)
    from ..operations.storage_foundation import storage_lock, StorageError
    try:
        with storage_lock(Path(cfg["paths"]["state"]), run_id="annotated-catalog-" + export_date):
            return _export_catalog_impl(cfg, **options)
    except StorageError as exc:
        raise ExportValidationError(str(exc)) from exc


def _export_catalog_impl(
    cfg: dict[str, Any],
    *,
    language: str,
    export_date: str,
    no_images: bool,
    run_id: str | None = None,
    selection_id: str | None = None,
    research_release: bool = False,
    release_mode: str = PREVIEW,
    annotation_plan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """导出一个正式全量清单；整个过程只读取来源并写入 exports 目录。"""
    _validate_date(export_date)
    if research_release:
        release_mode = PRODUCTION_RELEASE
    release_mode = _release_mode(release_mode)
    if release_mode == ANNOTATED_RELEASE:
        if language != "zh":
            raise ExportValidationError("ANNOTATED_RELEASE_ZH_ONLY")
        if selection_id:
            raise ExportValidationError("ANNOTATED_RELEASE_REQUIRES_FULL_CURRENT_SET")
        if not isinstance(annotation_plan, dict) or not annotation_plan:
            raise ExportValidationError("ANNOTATED_RELEASE_PLAN_REQUIRED")
    elif annotation_plan is not None:
        raise ExportValidationError("ANNOTATION_PLAN_REQUIRES_ANNOTATED_RELEASE")
    try:
        profile = load_profile(cfg, language=language, no_images=no_images)
        if release_mode == ANNOTATED_RELEASE:
            profile = annotated_profile(profile)
    except ExportProfileError as exc:
        raise ExportValidationError(str(exc)) from exc
    if profile.language != language:
        raise ExportValidationError(f"EXPORT_PROFILE_LANGUAGE_MISMATCH: {profile.profile_id}")
    source = resolve_formal_source(cfg, export_date=export_date, requested_run_id=run_id, profile=profile)
    if release_mode == ANNOTATED_RELEASE and source.kind != "SQLITE_CURRENT":
        raise ExportValidationError("ANNOTATED_RELEASE_REQUIRES_SQLITE_CURRENT")
    if release_mode == PRODUCTION_RELEASE:
        if language != "zh":
            raise ExportValidationError("RESEARCH_RELEASE_ZH_ONLY")
        if source.kind not in {"SQLITE_CURRENT", "FILE_CURRENT"}:
            raise ExportValidationError("RESEARCH_RELEASE_REQUIRES_SQLITE_APPLIED_SOURCE")
    artifact_source_commit_id = source.source_commit_id or _commit_id_for_run(_database_path(cfg), source.run_id)
    selection_source_commit_id = None
    if selection_id and research_release and source.kind == "FILE_CURRENT":
        raise ExportValidationError("FILE_STRICT_RELEASE_REQUIRES_FULL_CATALOG")
    if selection_id:
        from ..extraction.selections import SelectionService
        from ..extraction.file_lists import FileLists
        selection = (FileLists(cfg, "selection") if source.kind == "FILE_CURRENT" else SelectionService(_database_path(cfg))).get(selection_id)
        if not selection:
            raise ExportValidationError(f"SELECTION_NOT_FOUND: {selection_id}")
        members = set(selection["members"]); source_skus = {str(r.get("sku") or "") for r in source.records}
        missing = sorted(members - source_skus)
        if missing:
            raise ExportValidationError(f"SELECTION_MEMBER_NOT_IN_FORMAL_SOURCE: {','.join(missing[:10])}")
        source = ExportSource(source.export_date, source.run_id, source.kind,
                              tuple(r for r in source.records if str(r.get("sku") or "") in members),
                              source.source_master_file_hash, source.directory, source.source_commit_id,
                              source.presence_source_commit_id)
        selection_source_commit_id = selection.get("source_commit_id")
    validate_source_records(source.records, export_date=export_date)
    dictionary_hash = None
    fallback_counts: dict[str, int] = {}
    unresolved_brand_ids: list[str] = []
    historical_localization_reuse: dict[str, Any] = {}
    repair_report: ExportRepairReport | None = None
    repair_allowed_tokens: set[str] = set()
    if language == "es":
        validate_spanish_source_fields(source.records)
        rows = build_es_rows(source.records)
        es_projection_report = build_es_projection_report(source.records, rows)
        rows, delivery_note_cleanup = _clean_delivery_notes(cfg, rows, language="es", business=release_mode == PRODUCTION_RELEASE)
    elif language == "zh":
        projection_cfg = cfg
        if release_mode == ANNOTATED_RELEASE and annotation_plan.get('from_tracking') is True:
            from .difference_whitelist import conflict_tracking_from_config, DifferenceWhitelistError
            try:
                tracking_registry = conflict_tracking_from_config(cfg)
            except DifferenceWhitelistError as exc:
                raise ExportValidationError(str(exc)) from exc
            if tracking_registry is None:
                raise ExportValidationError('ANNOTATED_TRACKING_NOT_ENABLED')
            # The existing difference registry has independent, exact-match
            # CONFIRMED brand exceptions. Enable them only for this explicit
            # annotated run; unresolved tracking entries still grant no QA waiver.
            projection_cfg = {**cfg, 'export_difference_whitelist': {
                'enabled': True, 'path': tracking_registry.registry_path}}
        projection = build_final_zh_projection(projection_cfg, source, release_mode=release_mode)
        rows = [dict(row) for row in projection.rows]
        fallback_counts = projection.fallback_counts
        dictionary_hash = projection.dictionary_hash
        unresolved_brand_ids = list(projection.unresolved_brand_ids)
        repair_allowed_tokens = set(projection.allowed_tokens)
        repair_report = projection.repair_report
        repair_audit = projection.repair_audit
        final_zh_rows_hash = projection.rows_hash
        delivery_note_cleanup = projection.delivery_note_cleanup
    else:
        raise ExportValidationError(f"EXPORT_LANGUAGE_UNSUPPORTED: {language}")
    validate_output_rows(rows)
    repair_audit: dict[str, Any] | None = locals().get("repair_audit")
    repair_report_path: Path | None = None
    final_zh_rows_hash = locals().get("final_zh_rows_hash")
    annotation_audit = None
    baseline_rows = None
    if release_mode == ANNOTATED_RELEASE:
        from .annotated import apply_annotation_plan, build_tracking_annotation_plan, original_price_notices, AnnotatedDeliveryError
        from .difference_whitelist import conflict_tracking_from_config, DifferenceWhitelistError
        validate_spanish_source_fields(source.records)
        strict_result, master_quality = _research_release_result(cfg, source, rows)
        baseline_rows = [dict(row) for row in rows]
        try:
            registry = conflict_tracking_from_config(cfg)
            if annotation_plan.get('from_tracking') is True:
                price_disclosure = annotation_plan.get('retain_invalid_original_prices', False)
                if not isinstance(price_disclosure, bool):
                    raise AnnotatedDeliveryError('ANNOTATED_PRICE_POLICY_BOOLEAN_REQUIRED')
                annotation_plan = build_tracking_annotation_plan(
                    source, registry, repair_audit or {},
                    authorization_ref=annotation_plan.get('authorization_ref'),
                    authorization_text=annotation_plan.get('authorization_text'),
                )
                if price_disclosure and master_quality.get('issues'):
                    annotation_plan['original_price_notices'] = original_price_notices(source, rows, master_quality)
            rows, annotation_audit = apply_annotation_plan(
                source, rows, annotation_plan, source_hash=canonical_source_hash(source.records),
                repair_audit=repair_audit or {}, strict_audit=strict_result.as_dict(),
                conflict_registry=registry,
                master_quality=master_quality,
            )
        except (AnnotatedDeliveryError, DifferenceWhitelistError) as exc:
            raise ExportValidationError(str(exc)) from exc
        validate_zh_rows_against_source(rows, source.records)
        validate_output_rows(rows)
        final_zh_rows_hash = canonical_export_rows_hash(rows)
    if release_mode == PRODUCTION_RELEASE:
        release_audit = validate_production_release(cfg, source, rows)

    date_compact = export_date.replace("-", "")
    output_name = profile.filename_for(date_compact)
    if selection_id:
        output_name = output_name.replace(".xlsx", f"_Selection_{selection_id}.xlsx")
    output_path = export_output_path(cfg, output_name, release_mode)
    headers = [str(column["header"]) for column in profile.columns]
    expected_skus = {str(r["编号"]) for r in rows}
    if release_mode == ANNOTATED_RELEASE:
        reused = _reuse_annotated_bundle(output_path, source, rows, headers, annotation_audit)
        if reused is not None:
            return reused
    image_root = (Path(cfg["paths"]["images"]) / "derivatives" / "excel_250") if not no_images else None
    image_eligibility = _resolve_image_eligibility(cfg, source.records, image_root) if image_root else None
    # 先写入并验证旁路临时文件；工作簿和 manifest 通过校验后成对发布，
    # 避免验证失败或 manifest 写入失败时留下半套导出物。
    preview_path = output_path.with_name(f".{output_path.stem}.{uuid.uuid4().hex}.preview.xlsx")
    try:
        image_stats = write_catalog_xlsx(
            preview_path, headers=headers, rows=rows, workbook_format=profile.workbook_format,
            image_root=image_root,
            embed_images=not no_images,
            image_eligibility=image_eligibility,
            preserve_annotations=True,  # Already projected and audited above.
        )
        _verify_written_workbook(preview_path, headers=headers, expected_skus=expected_skus,
                                 expect_images=not no_images, expected_image_count=image_stats["embedded_count"],
                                 expected_sku_order=[str(row["编号"]) for row in rows])
        if not no_images and image_stats["embedded_count"] + image_stats["missing_count"] != len(rows):
            raise ExportValidationError("EXPORT_IMAGE_COVERAGE_MISMATCH")
        source_hash = canonical_source_hash(source.records)
        manifest = {
            "run_id": source.run_id,
            "export_date": export_date,
            "sku_count": len(rows),
            "sku_set_hash": _sku_set_hash(expected_skus),
            "source_master_hash": source_hash,
            "source_master_file_hash": source.source_master_file_hash,
            "source_kind": source.kind,
            "presence_source_commit_id": source.presence_source_commit_id,
            "profile_id": profile.profile_id,
            "profile_version": profile.version,
            "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "output_file": output_path.name,
            "validation_results": {
                "source_records": "PASS",
                "output_rows": "PASS",
                "workbook": "PASS",
            },
            "detail_retry_ids": _detail_retry_ids(source),
            "image_profile": "excel_250_white_v1" if not no_images else None,
            "image_embedded_count": image_stats["embedded_count"],
            "image_missing_count": image_stats["missing_count"],
            "missing_image_skus": sorted(image_stats.get("missing_skus", [])),
            "image_eligible_count": sum(1 for eligible in (image_eligibility or {}).values() if eligible),
            "selection_id": selection_id,
            "selection_source_commit_id": selection_source_commit_id,
            "artifact_source_commit_id": artifact_source_commit_id,
            "release_mode": release_mode.casefold(),
            "output_sha256": hashlib.sha256(preview_path.read_bytes()).hexdigest(),
            "delivery_note_cleanup": delivery_note_cleanup,
        }
        if release_mode == PRODUCTION_RELEASE:
            manifest["strict_release_audit"] = release_audit
        if release_mode == ANNOTATED_RELEASE:
            from .annotated import full_delivery_rows_hash, verify_annotation_delivery
            published_rows = _read_catalog_rows(preview_path, headers)
            try:
                verify_annotation_delivery(source, baseline_rows, published_rows, annotation_audit)
            except ValueError as exc:
                raise ExportValidationError(str(exc)) from exc
            published_full_hash = full_delivery_rows_hash(published_rows, headers)
            if published_full_hash != annotation_audit["full_rows_hash"]:
                raise ExportValidationError("ANNOTATED_PUBLISHED_ROWS_OR_NOTES_CHANGED")
            manifest["annotated_delivery_audit"] = {
                **annotation_audit, "published_full_rows_hash": published_full_hash,
                "research_verified": False, "annotated_delivery_ready": True,
            }
        if language == "es":
            # Persist before/after evidence atomically with the workbook.
            manifest["spanish_projection"] = es_projection_report
        if language == "zh":
            manifest["dictionary_hash"] = dictionary_hash
            manifest["dictionary_fallback_counts"] = fallback_counts
            manifest["dictionary_unresolved_brand_ids"] = unresolved_brand_ids
            if historical_localization_reuse:
                manifest["historical_localization_reuse"] = historical_localization_reuse
            manifest["export_repair"] = {
                "engine_version": ExportRepairEngine.VERSION,
                "audit_findings": int((repair_audit or {}).get("audit_findings") or 0),
                "affected_fields": int((repair_audit or {}).get("affected_fields") or 0),
                "affected_skus": int((repair_audit or {}).get("affected_skus") or 0),
                "field_pass_rate": float((repair_audit or {}).get("field_pass_rate") or 0),
                "p0_findings": int((repair_audit or {}).get("p0_findings") or 0),
                "unresolved_blocking_count": int((repair_audit or {}).get("unresolved_blocking_count") or 0),
                "release_ready": bool((repair_audit or {}).get("release_ready")),
                "repair_count": len(repair_report.events) if repair_report else 0,
                "audited_zh_rows_hash": final_zh_rows_hash,
            }
        manifest_path = output_path.with_suffix(".manifest.json")
        if repair_report is not None:
            repair_report_path = output_path.with_suffix(".repair-report.json")
            manifest["export_repair"]["repair_report"] = repair_report_path.name
        published_zh_rows_hash = None
        if language == "zh":
            published_zh_rows_hash = canonical_export_rows_hash(_read_catalog_rows(preview_path, headers))
            if published_zh_rows_hash != final_zh_rows_hash:
                raise ExportValidationError("PUBLISHED_ROWS_DIFFER_FROM_AUDITED_ROWS")
            manifest["export_repair"]["published_zh_rows_hash"] = published_zh_rows_hash
            manifest["export_repair"]["release_ready"] = bool((repair_audit or {}).get("release_ready"))
        repair_payload = repair_report.as_dict() if repair_report is not None else None
        if repair_payload is not None:
            manifest["repair_report_digest"] = _json_digest(repair_payload)
        if release_mode == PREVIEW:
            validate_preview_destination(output_path)
        elif release_mode == ANNOTATED_RELEASE:
            if any(p.exists() or p.is_symlink() for p in (
                output_path, manifest_path, repair_report_path,
            ) if p is not None):
                raise ExportValidationError("ANNOTATED_DESTINATION_CHANGED_DURING_BUILD")
        _publish_export_bundle(
            preview_path, output_path, manifest_path, manifest,
            repair_report_path=repair_report_path,
            repair_report=repair_payload,
        )
        if selection_id:
            from ..delivery.artifacts import ArtifactService
            from ..extraction.file_lists import FileArtifacts
            (FileArtifacts(cfg) if source.kind == "FILE_CURRENT" else ArtifactService(_database_path(cfg))).record(
                artifact_id=f"artifact_{hashlib.sha256((str(output_path)+source.run_id).encode()).hexdigest()[:16]}",
                artifact_type="XLSX", file_path=output_path, row_count=len(rows), selection_id=selection_id,
                profile_id=profile.profile_id, language=language,
                image_profile="excel_250_white_v1" if not no_images else None,
                source_commit_id=artifact_source_commit_id, selection_source_commit_id=selection_source_commit_id,
                manifest_path=manifest_path,
            )
    finally:
        if preview_path.exists():
            preview_path.unlink()
    return {
        "output": str(output_path),
        "manifest": str(manifest_path),
        "run_id": source.run_id,
        "sku_count": len(rows),
        "source_kind": source.kind,
        "profile": profile.profile_id,
        "image_embedded_count": image_stats["embedded_count"],
        "image_missing_count": image_stats["missing_count"],
        "missing_image_skus": sorted(image_stats.get("missing_skus", [])),
        "image_eligible_count": sum(1 for eligible in (image_eligibility or {}).values() if eligible),
        "selection_id": selection_id,
        "artifact_source_commit_id": artifact_source_commit_id,
        "release_mode": release_mode.casefold(),
        "repair_report": str(repair_report_path) if repair_report_path else None,
        "repair_audit": repair_audit,
        "audited_zh_rows_hash": final_zh_rows_hash,
        "published_zh_rows_hash": published_zh_rows_hash,
        **({"annotated_delivery_audit": manifest["annotated_delivery_audit"], "idempotent_reuse": False}
           if release_mode == ANNOTATED_RELEASE else {}),
    }


_HISTORICAL_LOCALIZATION_FIELDS = (
    ("name_es", "name_zh"),
    ("spec_es", "spec_zh"),
    ("desc_es", "desc_zh"),
    ("details_es", "details_zh"),
)


def _reuse_source_bound_localizations(
    cfg: dict[str, Any], records: Iterable[dict[str, Any]],
) -> tuple[tuple[dict[str, Any], ...], dict[str, Any]]:
    """Reuse PRIMARY Chinese values for an immutable historical snapshot.

    The snapshot remains authoritative for SKU membership and every Spanish
    fact. A Chinese field is copied only when the same SKU exists in PRIMARY,
    that field's Spanish source is unchanged, the localization is fresh, and
    the target visibly contains Chinese. This keeps the reuse field-scoped and
    prevents a newer product revision from leaking into an older export.
    """
    if str((cfg.get("storage") or {}).get("mode") or "EXCEL_PRIMARY").upper() != "SQLITE_PRIMARY":
        return tuple(records), {}

    from ..database.repository import ProductionRepository, ProductionRepositoryError

    try:
        references = ProductionRepository(_database_path(cfg)).load_current_export_records(
            include_non_current=True,
        )
    except ProductionRepositoryError as exc:
        raise ExportValidationError(f"HISTORICAL_LOCALIZATION_REFERENCE_ERROR: {exc}") from exc

    reference_by_sku = {
        str(record.get("sku") or "").strip(): record
        for record in references
        if str(record.get("sku") or "").strip()
    }
    field_counts = {target: 0 for _, target in _HISTORICAL_LOCALIZATION_FIELDS}
    source_changed_counts = {target: 0 for _, target in _HISTORICAL_LOCALIZATION_FIELDS}
    no_reference_count = 0
    output: list[dict[str, Any]] = []
    for record in records:
        hydrated = dict(record)
        sku = str(record.get("sku") or "").strip()
        reference = reference_by_sku.get(sku)
        if reference is None:
            no_reference_count += 1
            output.append(hydrated)
            continue
        source_bound_fields: list[str] = []
        from ..localization.provenance import coerce_field_provenance
        provenance = coerce_field_provenance(reference.get("zh_field_provenance"))
        for source_field, target_field in _HISTORICAL_LOCALIZATION_FIELDS:
            historical_source = _normalized_source_identity(record.get(source_field))
            current_source = _normalized_source_identity(reference.get(source_field))
            if not historical_source:
                # Source-absent fields must remain absent in the target.
                hydrated[target_field] = None
                continue
            if historical_source != current_source:
                source_changed_counts[target_field] += 1
                continue
            canonical = {
                "name_zh": "name", "spec_zh": "spec",
                "desc_zh": "description", "details_zh": "details",
            }[target_field]
            metadata = provenance.get(canonical) or {}
            if metadata.get("source_hash"):
                from ..services.hashing import localization_field_source_hash
                if metadata["source_hash"] != localization_field_source_hash(reference, canonical):
                    source_changed_counts[target_field] += 1
                    continue
            freshness = str(
                metadata.get("freshness_status")
                or reference.get("zh_freshness_status")
                or ""
            ).upper()
            if freshness not in {"CURRENT", "FRESH"}:
                continue
            target_value = str(metadata.get("value") or reference.get(target_field) or "").strip()
            if not target_value or not _CJK_RE.search(target_value):
                continue
            hydrated[target_field] = target_value
            source_bound_fields.append(target_field)
            field_counts[target_field] += 1
        if source_bound_fields:
            hydrated["_source_bound_localization_fields"] = tuple(source_bound_fields)
        output.append(hydrated)

    return tuple(output), {
        "reference": "SQLITE_PRIMARY_FIELD_SOURCE_MATCH",
        "field_reuse_counts": field_counts,
        "source_changed_counts": source_changed_counts,
        "sku_without_reference_count": no_reference_count,
    }


def _normalized_source_identity(value: Any) -> str:
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    text = "\n".join(line.rstrip() for line in text.strip().split("\n"))
    # The detail parser historically inserted a separator inside a compound
    # Spanish key (for example ``Material: de revestimiento``). Treat only
    # those connector forms as punctuation-equivalent; values after a real
    # key separator remain significant.
    text = re.sub(
        r"\b(Capacidad|Material|Tama(?:ñ|n)o):\s+(?=(?:de\b|del\b|máx\.|max\.))",
        r"\1 ", text, flags=re.IGNORECASE,
    )
    # Quantity abbreviations and their expanded form own the same fact.
    text = re.sub(
        r"\b(?:uds?|unid(?:ades)?)\.?(?=\s|$)",
        "unidades", text, flags=re.IGNORECASE,
    )
    return text


def _commit_id_for_run(db_path: Path, run_id: str | None) -> str | None:
    if not run_id or not db_path.exists():
        return None
    from ..database.connection import connect
    with connect(db_path) as db:
        row = db.execute("SELECT commit_id FROM commit_batches WHERE run_id=? AND status='COMMITTED'", (run_id,)).fetchone()
    return str(row[0]) if row else None


def resolve_formal_source(
    cfg: dict[str, Any],
    *,
    export_date: str,
    requested_run_id: str | None,
    profile: ExportProfile,
) -> ExportSource:
    """解析唯一正式 run；最新正式 run 才允许直接读取 Master CURRENT。"""
    from ..operations.file_pipeline import enabled as file_pipeline_enabled, read_current
    if file_pipeline_enabled(cfg):
        try:
            generation, directory, commit = read_current(cfg)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ExportValidationError(f"FILE_EXPORT_COMMIT_UNVERIFIED:{exc}") from exc
        if commit["date"] != export_date or (requested_run_id and requested_run_id != commit["run_id"]):
            raise ExportValidationError("FILE_EXPORT_SOURCE_NOT_CURRENT")
        policy = profile.source_policy
        qa = json.loads((directory / "qa_report.json").read_text(encoding="utf-8"))
        report = json.loads((directory / "run_report.json").read_text(encoding="utf-8"))
        if (report.get("run_id") != commit["run_id"] or report.get("dry_run") is not False
                or report.get("commit_status") != (policy.get("required_commit_status") or "FULL_COMMIT")
                or qa.get("passed") is not True or qa.get("state") not in policy.get("allowed_qa_states", ())):
            raise ExportValidationError("FILE_EXPORT_SOURCE_QA_BLOCKED")
        from ..operations.file_collection_quality import review_collection
        from ..operations.file_delta import master_source
        from ..operations.file_release import bind_approved_translations
        # Re-run the historical gate before a file generation becomes a
        # formal export source, including older pilot commit manifests.
        history = [r for r in commit.get("collection_history", ()) if r.get("run_id") != commit["run_id"]]
        try:
            quality, _ = review_collection(cfg, report, prior_metrics=history)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ExportValidationError(f"FILE_EXPORT_COLLECTION_EVIDENCE_INVALID:{exc}") from exc
        if quality.state not in {"COLLECTION_OK", "COLLECTION_WARN"}:
            raise ExportValidationError(f"FILE_EXPORT_COLLECTION_QUALITY_BLOCKED:{quality.state}")
        try:
            from ..lite import store
            if store.enabled(cfg):
                records = store.records(cfg, generation, commit, delivery=True)
            else:
                records = bind_approved_translations(
                    cfg, tuple(load_current(master_source(generation, commit)).values()),
                    generation=generation if "localization_approvals.json" in commit["files"] else None,
                )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ExportValidationError(f"FILE_EXPORT_LOCALIZATION_EVIDENCE_INVALID:{exc}") from exc
        if len(records) != commit["sku_count"]:
            raise ExportValidationError("FILE_EXPORT_SKU_COUNT_MISMATCH")
        return ExportSource(export_date=export_date, run_id=commit["run_id"], kind="FILE_CURRENT",
                            records=records, source_master_file_hash=commit["files"]["Action_Master.xlsx"],
                            directory=directory, source_commit_id=commit.get("generation_id", commit["run_id"]),
                            presence_source_commit_id=commit["run_id"])
    # Once SQLite PRIMARY is active, the latest committed DB head is the
    # authoritative CURRENT source for that date. Historical dates continue to
    # use immutable formal snapshots because the DB is append-only and does not
    # expose a time-travel CURRENT view yet.
    if str((cfg.get("storage") or {}).get("mode") or "EXCEL_PRIMARY").upper() == "SQLITE_PRIMARY":
        sqlite_source = _resolve_sqlite_current_source(
            cfg, export_date=export_date, requested_run_id=requested_run_id,
        )
        if sqlite_source is not None:
            return sqlite_source
    candidates = _formal_snapshot_candidates(Path(cfg["paths"]["snapshots"]), export_date, profile.source_policy)
    if requested_run_id:
        candidates = [candidate for candidate in candidates if candidate["run_id"] == requested_run_id]
        if not candidates:
            raise ExportValidationError(f"FORMAL_RUN_NOT_FOUND: {requested_run_id} on {export_date}")
    if not candidates:
        raise ExportValidationError(f"NO_FORMAL_EXPORT_SOURCE: {export_date}")
    if len(candidates) != 1:
        raise ExportValidationError(f"AMBIGUOUS_FORMAL_EXPORT_SOURCE: {export_date}")
    selected = candidates[0]
    master = Path(cfg["paths"]["master"])
    latest_master_run = _latest_successful_master_run(master, profile.source_policy)
    if latest_master_run == selected["run_id"]:
        records = tuple(load_current(master).values())
        return ExportSource(
            export_date=export_date,
            run_id=selected["run_id"],
            kind="MASTER_CURRENT",
            records=records,
            source_master_file_hash=_sha256_file(master),
            directory=selected["directory"],
        )
    snapshot_records = _read_csv_records(selected["directory"] / "products_normalized.csv")
    records = tuple(_merge_detail_retries(selected["directory"], snapshot_records))
    if not records:
        raise ExportValidationError(f"FORMAL_SNAPSHOT_PRODUCTS_MISSING: {selected['directory']}")
    return ExportSource(
        export_date=export_date,
        run_id=selected["run_id"],
        kind="FORMAL_SNAPSHOT",
        records=records,
        source_master_file_hash=None,
        directory=selected["directory"],
    )


def _resolve_sqlite_current_source(
    cfg: dict[str, Any], *, export_date: str, requested_run_id: str | None,
) -> ExportSource | None:
    from ..database.integration import database_path
    from ..database.repository import ProductionRepository, ProductionRepositoryError

    try:
        repo = ProductionRepository(database_path(cfg))
        latest = repo.latest_commit_info()
        if latest:
            scope = latest.get('commit_scope', 'FULL_OBSERVATION')
            if scope == 'POSITIVE_FACTS_ONLY':
                raise ExportValidationError('SQLITE_POSITIVE_FACTS_ONLY_NOT_RELEASE_READY')
            if scope not in {'FULL_OBSERVATION', 'HISTORICAL_FACTS_ONLY'}:
                raise ExportValidationError('SQLITE_COMMIT_SCOPE_INVALID')
        observation = repo.latest_observation_commit_info()
        if not observation:
            return None
        info = repo.commit_info(requested_run_id) if requested_run_id else observation
    except ProductionRepositoryError as exc:
        raise ExportValidationError(str(exc)) from exc
    if not info or str(info.get("run_date") or "") != export_date:
        return None
    authoritative = observation
    if authoritative and info.get("run_id") != authoritative.get("run_id"):
        # A historical commit cannot be reconstructed from the current DB
        # projection; force the immutable snapshot path instead.
        return None
    records = tuple(repo.load_current_export_records())
    after = repo.latest_commit_info()
    if (latest or {}).get("commit_id") != (after or {}).get("commit_id"):
        raise ExportValidationError("SQLITE_EXPORT_HEAD_CHANGED_DURING_READ")
    if not records:
        raise ExportValidationError("SQLITE_CURRENT_SOURCE_EMPTY")
    return ExportSource(
        export_date=export_date, run_id=str(info["run_id"]), kind="SQLITE_CURRENT",
        records=records, source_master_file_hash=None, directory=None,
        source_commit_id=str((latest or info)["commit_id"]), presence_source_commit_id=str(info["commit_id"]),
    )


def _formal_snapshot_candidates(snapshots: Path, export_date: str, policy: dict[str, Any]) -> list[dict[str, Any]]:
    date_dir = snapshots / export_date
    if not date_dir.exists():
        return []
    allowed_qa = {str(value) for value in policy.get("allowed_qa_states") or ()}
    required_commit = str(policy.get("required_commit_status") or "FULL_COMMIT")
    candidates: list[dict[str, Any]] = []
    for directory in date_dir.iterdir():
        if not directory.is_dir():
            continue
        report_path, qa_path = directory / "run_report.json", directory / "qa_report.json"
        if not report_path.exists() or not qa_path.exists():
            continue
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
            qa = json.loads(qa_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ExportValidationError(f"FORMAL_SNAPSHOT_JSON_INVALID: {directory}") from exc
        if not isinstance(report, dict) or not isinstance(qa, dict):
            raise ExportValidationError(f"FORMAL_SNAPSHOT_JSON_INVALID: {directory}")
        run_id = str(report.get("run_id") or "")
        if not run_id or str(report.get("run_date") or report.get("observation_date") or "") != export_date:
            continue
        if str(report.get("commit_status") or "") != required_commit:
            continue
        if policy.get("reject_dry_run", True) and _is_truthy(report.get("dry_run")):
            continue
        if not bool(qa.get("passed")) or str(qa.get("state") or "") not in allowed_qa:
            continue
        candidates.append({"run_id": run_id, "directory": directory, "report": report, "qa": qa})
    return candidates


def _latest_successful_master_run(master: Path, policy: dict[str, Any]) -> str | None:
    if not master.exists():
        raise ExportValidationError(f"MASTER_MISSING: {master}")
    allowed_qa = {str(value) for value in policy.get("allowed_qa_states") or ()}
    workbook = openpyxl.load_workbook(master, read_only=True, data_only=True)
    try:
        if "05_RUN_LOG" not in workbook.sheetnames:
            raise ExportValidationError("MASTER_RUN_LOG_MISSING")
        ws = workbook["05_RUN_LOG"]
        rows = ws.iter_rows(values_only=True)
        headers = list(next(rows, ()) or ())
        index = {str(value): pos for pos, value in enumerate(headers)}
        required = {"Run ID", "QA状态", "运行状态"}
        if not required.issubset(index):
            raise ExportValidationError(f"MASTER_RUN_LOG_SCHEMA_MISSING: {sorted(required - set(index))}")
        successful: list[str] = []
        for row in rows:
            run_id = str(row[index["Run ID"]] or "").strip()
            qa_state = str(row[index["QA状态"]] or "").strip()
            status = str(row[index["运行状态"]] or "").strip()
            if run_id and qa_state in allowed_qa and status == "SUCCESS":
                successful.append(run_id)
        return successful[-1] if successful else None
    finally:
        workbook.close()


def validate_source_records(records: Iterable[dict[str, Any]], *, export_date: str) -> None:
    """验证 SKU、状态、价格和 URL；不在此处修补来源数据。"""
    rows = list(records)
    if not rows:
        raise ExportValidationError("EXPORT_SOURCE_EMPTY")
    skus: set[str] = set()
    for row in rows:
        sku = str(row.get("sku") or "").strip()
        if not sku:
            raise ExportValidationError("EXPORT_SOURCE_EMPTY_SKU")
        if sku in skus:
            raise ExportValidationError(f"EXPORT_SOURCE_DUPLICATE_SKU: {sku}")
        skus.add(sku)
        if str(row.get("status") or "").strip() != "CURRENT":
            raise ExportValidationError(f"EXPORT_SOURCE_NON_CURRENT_SKU: {sku}")
        current = _required_price(row.get("current_price"), sku=sku, field="current_price")
        original = _optional_price(row.get("original_price"), sku=sku, field="original_price")
        if original is not None and not math.isfinite(original):
            raise ExportValidationError(f"EXPORT_SOURCE_BAD_PRICE: {sku}/original_price")
        product_url = str(row.get("product_url") or "").strip()
        if not _is_http_url(product_url):
            raise ExportValidationError(f"EXPORT_SOURCE_BAD_PRODUCT_URL: {sku}")
        image_url = str(row.get("image_url") or "").strip()
        if image_url and not _is_http_url(image_url):
            raise ExportValidationError(f"EXPORT_SOURCE_BAD_IMAGE_URL: {sku}")
        last_seen = str(row.get("last_seen") or "").strip()
        if not last_seen:
            raise ExportValidationError(f"EXPORT_SOURCE_COLLECTION_DATE_MISSING: {sku}")
        if last_seen[:10] != export_date:
            raise ExportValidationError(f"EXPORT_SOURCE_COLLECTION_DATE_MISMATCH: {sku}/{last_seen}")
        if current <= 0:
            raise ExportValidationError(f"EXPORT_SOURCE_BAD_PRICE: {sku}/current_price")
        if original is not None and original <= 0:
            raise ExportValidationError(f"EXPORT_SOURCE_BAD_PRICE: {sku}/original_price")


def validate_spanish_source_fields(records: Iterable[dict[str, Any]]) -> None:
    """西语事实列含中文说明发生源污染，必须阻断正式 ES 导出。"""
    for row in records:
        sku = str(row.get("sku") or "").strip()
        for field in ("name_es", "cat1_es", "cat2_es", "spec_es", "unit_price", "desc_es", "details_es", "raw_tags"):
            value = _text(row.get(field))
            if value and _CJK_RE.search(value):
                raise ExportValidationError(f"EXPORT_SOURCE_NON_SPANISH_FACT: {sku}/{field}")


def build_es_rows(records: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """构建 Profile v1 西班牙语行；不使用任何中文字典。"""
    ordered = sorted(records, key=_sku_sort_key)
    return [
        {
            "图片": None,
            "编号": str(record.get("sku") or "").strip(),
            "标题": _text(record.get("name_es")),
            "分类1": _text(record.get("cat1_es")),
            "分类2": _text(record.get("cat2_es")),
            "规格": _text(record.get("spec_es")),
            "折后价": _required_price(record.get("current_price"), sku=str(record.get("sku")), field="current_price"),
            "原价": _display_original_price(record),
            "单价": _text(record.get("unit_price")),
            "描述": _text_or_none(record.get("desc_es")),
            "产品详情": omit_exact_invalid_substance(
                project_spanish_details(record.get("details_es")), record.get("details_es")
            ),
            "图片链接": _text_or_none(record.get("image_url")),
            "商品链接": _text(record.get("product_url")),
            "备注": _es_remarks(record),
        }
        for record in ordered
    ]


def build_es_projection_report(records: Iterable[dict[str, Any]], rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Audit display-only repairs without approving malformed source facts."""
    source = {str(record.get("sku") or "").strip(): record for record in records}
    events: list[dict[str, Any]] = []
    findings: list[dict[str, str]] = []
    for row in rows:
        sku = str(row["编号"])
        record = source[sku]
        before = _text_or_none(record.get("details_es"))
        after = row["产品详情"]
        if before != after:
            rule = (OMIT_INVALID_SUBSTANCE_RULE if has_exact_invalid_substance(before)
                    and after != project_spanish_details(before) else "COMPOUND_LABEL_AND_EXACT_DUPLICATE_DISPLAY")
            events.append({"sku": sku, "field": "details_es", "before": before, "after": after,
                           "rule": rule, "rule_version": "1",
                           "source_hash": hashlib.sha256(str(before or "").encode("utf-8")).hexdigest()})
        findings.extend({"sku": sku, **finding} for finding in spanish_source_findings(record.get("desc_es"), record.get("details_es")))
    return {"version": "ES_DISPLAY_V1", "source_modified": False,
            "repaired_fields": len(events), "repaired_skus": len({e["sku"] for e in events}),
            "source_issue_fields": len({(f["sku"], f["field"]) for f in findings}),
            "source_issue_skus": len({f["sku"] for f in findings}),
            "events": events, "source_findings": findings}


def validate_output_rows(rows: Iterable[dict[str, Any]]) -> None:
    expected = {"图片", "编号", "标题", "分类1", "分类2", "规格", "折后价", "原价", "单价",
                "描述", "产品详情", "图片链接", "商品链接", "备注"}
    seen: set[str] = set()
    for row in rows:
        if set(row) != expected:
            raise ExportValidationError("EXPORT_OUTPUT_SCHEMA_MISMATCH")
        sku = str(row["编号"] or "").strip()
        if not sku or sku in seen:
            raise ExportValidationError(f"EXPORT_OUTPUT_DUPLICATE_OR_EMPTY_SKU: {sku}")
        seen.add(sku)
        if not isinstance(row["折后价"], (float, int)):
            raise ExportValidationError(f"EXPORT_OUTPUT_PRICE_NOT_NUMERIC: {sku}")
        original = row["原价"]
        if original is not None and (not isinstance(original, (float, int)) or original <= row["折后价"]):
            raise ExportValidationError(f"EXPORT_OUTPUT_INVALID_ORIGINAL_PRICE: {sku}")
        if not _is_http_url(str(row["商品链接"] or "")):
            raise ExportValidationError(f"EXPORT_OUTPUT_BAD_PRODUCT_URL: {sku}")


def validate_zh_rows_against_source(rows: Iterable[dict[str, Any]], records: Iterable[dict[str, Any]]) -> None:
    """中文导出只能改变派生字段，SKU、价格与 URL 必须和正式西语事实完全一致。"""
    expected = {str(record.get("sku") or "").strip(): record for record in records}
    actual = {str(row.get("编号") or "").strip(): row for row in rows}
    if set(actual) != set(expected):
        raise ExportValidationError("ZH_EXPORT_SKU_SET_MISMATCH")
    for sku, record in expected.items():
        row = actual[sku]
        if row["折后价"] != _required_price(record.get("current_price"), sku=sku, field="current_price"):
            raise ExportValidationError(f"ZH_EXPORT_PRICE_MISMATCH: {sku}")
        if row["原价"] != _display_original_price(record):
            raise ExportValidationError(f"ZH_EXPORT_ORIGINAL_PRICE_MISMATCH: {sku}")
        if _text_or_none(row["图片链接"]) != _text_or_none(record.get("image_url")):
            raise ExportValidationError(f"ZH_EXPORT_IMAGE_URL_MISMATCH: {sku}")
        if _text(row["商品链接"]) != _text(record.get("product_url")):
            raise ExportValidationError(f"ZH_EXPORT_PRODUCT_URL_MISMATCH: {sku}")


def canonical_source_hash(records: Iterable[dict[str, Any]]) -> str:
    normalized = []
    for record in sorted(records, key=_sku_sort_key):
        normalized.append({field: _canonical_value(record.get(field)) for field in _SOURCE_HASH_FIELDS})
    payload = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def canonical_export_rows_hash(rows: Iterable[dict[str, Any]]) -> str:
    """Hash the stable, publishable Chinese projection rather than SKU count."""
    normalized: list[dict[str, Any]] = []
    for row in sorted(rows, key=lambda item: str(item.get("编号") or "")):
        normalized.append({column: _hash_cell_value(row.get(column)) for column in _HASHED_ZH_COLUMNS})
    payload = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _hash_cell_value(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return format(float(value), ".15g")
    text = str(value).strip()
    # openpyxl materializes an empty string cell as None on read-back.  Both
    # representations mean an empty export field and must hash identically.
    return text or None


def _reuse_annotated_bundle(output: Path, source: ExportSource, rows: list[dict[str, Any]],
                           headers: list[str], annotation_audit: dict[str, Any]) -> dict[str, Any] | None:
    """Only reuse an intact, identical approved delivery; never overwrite it."""
    manifest_path = output.with_suffix(".manifest.json")
    repair_path = output.with_suffix(".repair-report.json")
    paths = (output, manifest_path, repair_path)
    if not any(p.exists() or p.is_symlink() for p in paths):
        return None
    try:
        if any(p.is_symlink() or not p.is_file() for p in paths):
            raise ValueError("incomplete or aliased bundle")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        audit = manifest["annotated_delivery_audit"]
        if not (
            manifest["release_mode"] == "annotated_release"
            and manifest["output_file"] == output.name
            and manifest["artifact_source_commit_id"] == source.source_commit_id
            and manifest["source_master_hash"] == canonical_source_hash(source.records)
            and manifest["output_sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()
            and audit["plan_digest"] == annotation_audit["plan_digest"]
            and audit["full_rows_hash"] == annotation_audit["full_rows_hash"]
            and audit["published_full_rows_hash"] == annotation_audit["full_rows_hash"]
            and audit["research_verified"] is False
            and audit["annotated_delivery_ready"] is True
            and audit == {**annotation_audit, "published_full_rows_hash": annotation_audit["full_rows_hash"],
                          "research_verified": False, "annotated_delivery_ready": True}
            and manifest["repair_report_digest"] == _json_digest(json.loads(repair_path.read_text(encoding="utf-8")))
        ):
            raise ValueError("bundle identity or approval differs")
        from .annotated import full_delivery_rows_hash
        published = _read_catalog_rows(output, headers)
        expected = [str(row["编号"]) for row in rows]
        if [str(row["编号"]) for row in published] != expected or len(set(expected)) != len(expected):
            raise ValueError("published SKU order or count differs")
        if full_delivery_rows_hash(published, headers) != annotation_audit["full_rows_hash"]:
            raise ValueError("published cells or notes differ")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ExportValidationError("ANNOTATED_EXISTING_ARTIFACT_UNTRUSTED_OR_DIFFERENT_PLAN") from exc
    return {
        "output": str(output), "manifest": str(manifest_path), "run_id": source.run_id,
        "sku_count": len(rows), "source_kind": source.kind, "profile": manifest["profile_id"],
        "artifact_source_commit_id": source.source_commit_id, "release_mode": "annotated_release",
        "image_embedded_count": manifest["image_embedded_count"],
        "image_missing_count": manifest["image_missing_count"],
        "missing_image_skus": manifest["missing_image_skus"],
        "image_eligible_count": manifest["image_eligible_count"], "selection_id": None,
        "repair_report": str(repair_path), "repair_audit": None,
        "audited_zh_rows_hash": manifest["export_repair"]["audited_zh_rows_hash"],
        "published_zh_rows_hash": manifest["export_repair"]["published_zh_rows_hash"],
        "annotated_delivery_audit": audit, "idempotent_reuse": True,
    }


def _release_mode(value: str) -> str:
    mode = str(value or PREVIEW).strip().upper()
    if mode not in {PREVIEW, PRODUCTION_RELEASE, ANNOTATED_RELEASE}:
        raise ExportValidationError(f"EXPORT_RELEASE_MODE_INVALID: {value}")
    return mode


def _verify_written_workbook(path: Path, *, headers: list[str], expected_skus: set[str],
                             expect_images: bool = False, expected_image_count: int = 0,
                             expected_sku_order: list[str] | None = None) -> None:
    workbook = openpyxl.load_workbook(path, read_only=False, data_only=True)
    try:
        if workbook.sheetnames != ["商品全量"]:
            raise ExportValidationError("EXPORT_XLSX_SHEET_MISMATCH")
        ws = workbook["商品全量"]
        actual_headers = [cell.value for cell in ws[1]]
        if actual_headers != headers or ws.freeze_panes != "A2":
            raise ExportValidationError("EXPORT_XLSX_HEADER_OR_FREEZE_MISMATCH")
        if ws.auto_filter.ref != f"A1:N{len(expected_skus) + 1}":
            raise ExportValidationError("EXPORT_XLSX_FILTER_MISMATCH")
        sku_column = headers.index("编号") + 1
        sku_list = [str(ws.cell(row=row, column=sku_column).value or "").strip() for row in range(2, ws.max_row + 1)]
        actual_skus = set(sku_list)
        if actual_skus != expected_skus or len(sku_list) != len(expected_skus) or len(actual_skus) != len(sku_list):
            raise ExportValidationError("EXPORT_XLSX_SKU_SET_MISMATCH")
        if expected_sku_order is not None and sku_list != expected_sku_order:
            raise ExportValidationError("EXPORT_XLSX_SKU_ORDER_MISMATCH")
        if expect_images and len(getattr(ws, "_images", ())) != expected_image_count:
            raise ExportValidationError("EXPORT_XLSX_IMAGE_COUNT_MISMATCH")
    finally:
        workbook.close()


def _read_catalog_rows(path: Path, headers: list[str]) -> list[dict[str, Any]]:
    workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        ws = workbook["商品全量"]
        actual_headers = [cell.value for cell in ws[1]]
        if actual_headers != headers:
            raise ExportValidationError("EXPORT_XLSX_HEADER_OR_FREEZE_MISMATCH")
        return [
            {str(header): values[index] for index, header in enumerate(headers)}
            for values in ws.iter_rows(min_row=2, values_only=True)
        ]
    finally:
        workbook.close()


def _read_csv_records(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return [dict(row) for row in csv.DictReader(handle)]


def _resolve_image_eligibility(
    cfg: dict[str, Any], records: Iterable[dict[str, Any]], image_root: Path,
) -> dict[str, bool]:
    """Resolve current-image eligibility without network access.

    A derivative is exportable only when the manifest says the current URL is
    available and its cache metadata is bound to the current master hash.
    Presence of a PNG file by itself is deliberately insufficient.
    """
    from ..images.assets import ImageManifest
    from ..images.derivatives import ImageDerivativeService

    image_cfg = cfg.get("images") or {}
    raw_manifest = image_cfg.get("manifest_path")
    manifest_path = Path(str(raw_manifest)) if raw_manifest else Path(cfg["paths"]["images"]) / "manifests" / "image_manifest.csv"
    if not manifest_path.is_absolute():
        manifest_path = Path(cfg["project_root"]) / manifest_path
    manifest = ImageManifest(manifest_path)
    eligibility: dict[str, bool] = {}
    for record in records:
        sku = str(record.get("sku") or "").strip()
        current_url = str(record.get("image_url") or "").strip()
        asset = manifest.records.get(sku)
        eligible = bool(asset and current_url and asset.source_image_url == current_url and asset.available)
        if eligible and (cfg.get("file_pipeline") or {}).get("lite_database") is True:
            eligible = (record.get("image_path")==asset.master_image_path and
                        record.get("image_sha256")==asset.master_hash)
        if eligible:
            master = Path(asset.master_image_path)
            if not master.is_absolute():
                master = Path(cfg["project_root"]) / master
            derivative = image_root / f"{sku}.png"
            metadata = derivative.with_suffix(".json")
            try:
                master_hash = hashlib.sha256(master.read_bytes()).hexdigest()
                cached = json.loads(metadata.read_text(encoding="utf-8"))
                expected_key = ImageDerivativeService.cache_key(master_hash, "excel_250_white_v1")
                with Image.open(derivative) as image:
                    image.load()
                    valid_png = image.format == "PNG" and image.size == (250, 250) and image.mode == "RGB"
                eligible = valid_png and asset.master_hash == master_hash and cached.get("cache_key") == expected_key
            except (OSError, ValueError, TypeError, UnidentifiedImageError, json.JSONDecodeError):
                eligible = False
        eligibility[sku] = eligible
    return eligibility


_DETAIL_EXPORT_FIELDS = ("name_es", "cat1_es", "cat2_es", "spec_es", "desc_es", "details_es", "product_url", "image_url")


def _detail_retry_ids(source: ExportSource) -> list[str]:
    """返回来源快照中实际存在的详情补抓目录，供 manifest 追溯。"""
    if source.directory is None:
        return []
    return [path.name for path in _iter_valid_detail_retry_dirs(source.directory)]


def _iter_valid_detail_retry_dirs(directory: Path) -> list[Path]:
    """只接受有完整成功报告的详情补抓目录。

    目录里可能同时保留失败/中断的历史尝试；这些尝试不能覆盖正式快照，
    否则会把不完整详情误当成已验证事实。
    """
    retry_root = directory / "detail_retries"
    if not retry_root.exists():
        return []
    valid: list[Path] = []
    for retry_dir in sorted(path for path in retry_root.iterdir() if path.is_dir()):
        report_path = retry_dir / "detail_retry_report.json"
        checkpoint = retry_dir / "detail_fetch.jsonl"
        if not report_path.exists() or not checkpoint.exists():
            continue
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(report, dict):
            continue
        planned = report.get("planned")
        completed = report.get("completed")
        pending_after = report.get("pending_after")
        if not bool(report.get("detail_retry_pass")):
            continue
        if planned is None or completed is None or pending_after is None:
            continue
        try:
            complete = int(planned) == int(completed) and int(pending_after) == 0
        except (TypeError, ValueError):
            complete = False
        if complete:
            valid.append(retry_dir)
    return valid


def _merge_detail_retries(directory: Path, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """将已落盘的 detail-retry 证据合并到历史快照的商品事实。"""
    retry_dirs = _iter_valid_detail_retry_dirs(directory)
    if not retry_dirs:
        return records
    by_sku = {str(row.get("sku") or ""): row for row in records}
    for retry_dir in retry_dirs:
        checkpoint = retry_dir / "detail_fetch.jsonl"
        if not checkpoint.exists():
            continue
        try:
            lines = checkpoint.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                payload = json.loads(line)
                sku = str(payload.get("sku") or "")
                detail = payload.get("detail") or {}
            except (json.JSONDecodeError, TypeError):
                continue
            if sku not in by_sku or not isinstance(detail, dict):
                continue
            for field in _DETAIL_EXPORT_FIELDS:
                value = detail.get(field)
                if value not in (None, ""):
                    by_sku[sku][field] = value
    return records


def _display_original_price(record: dict[str, Any]) -> float | None:
    current = _required_price(record.get("current_price"), sku=str(record.get("sku")), field="current_price")
    original = _optional_price(record.get("original_price"), sku=str(record.get("sku")), field="original_price")
    return original if original is not None and original > current else None


def _required_price(value: Any, *, sku: str, field: str) -> float:
    parsed = _optional_price(value, sku=sku, field=field)
    if parsed is None or not math.isfinite(parsed):
        raise ExportValidationError(f"EXPORT_SOURCE_BAD_PRICE: {sku}/{field}")
    return parsed


def _optional_price(value: Any, *, sku: str, field: str) -> float | None:
    if value is None or str(value).strip() == "":
        return None
    try:
        parsed = parse_price(value)
    except (TypeError, ValueError) as exc:
        raise ExportValidationError(f"EXPORT_SOURCE_BAD_PRICE: {sku}/{field}") from exc
    return None if parsed is None else float(parsed)


def _es_remarks(record: dict[str, Any]) -> str:
    values = ["Estado: CURRENT"]
    if parse_bool_zh(record.get("is_new_badge")):
        values.append("Nuevo")
    if parse_bool_zh(record.get("promotion")):
        values.append("Promoción")
    if parse_bool_zh(record.get("sustainable")):
        values.append("Sostenible")
    # The legacy Master and PRIMARY do not project a discount field equally.
    # Use the same validated price pair for both, explicitly labelling derived
    # arithmetic rather than presenting it as an official badge.
    current = _optional_price(record.get("current_price"), sku=str(record.get("sku")), field="current_price")
    original = _optional_price(record.get("original_price"), sku=str(record.get("sku")), field="original_price")
    if current is not None and original is not None and original > current and original > 0:
        values.append(f"Descuento calculado: {(original-current)/original*100:.2f}%")
    raw_tags = _text_or_none(record.get("raw_tags"))
    if raw_tags:
        values.append(f"Etiquetas oficiales: {raw_tags}")
    # Keep source omissions visible in the Spanish projection.  Do not invent
    # detail/category facts or silently turn an incomplete observation into a
    # complete row; the labels make the gap auditable for later detail retry.
    if not _text_or_none(record.get("desc_es")):
        values.append("Descripción no disponible en el registro fuente")
    if not _text_or_none(record.get("details_es")):
        values.append("Detalles pendientes")
    if not _text_or_none(record.get("cat2_es")):
        values.append("Categoría 2 pendiente")
    findings = spanish_source_findings(record.get("desc_es"), record.get("details_es"))
    for finding in findings:
        values.append(f"Revisar texto de origen: {finding['field']} ({finding['token']})")
    return "；".join(values)


def _sku_sort_key(record: dict[str, Any]) -> tuple[int, int, str]:
    sku = str(record.get("sku") or "").strip()
    if sku.isdigit():
        return (0, int(sku), sku)
    return (1, 0, sku)


def _is_http_url(value: str) -> bool:
    parsed = urlparse(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _validate_date(value: str) -> None:
    try:
        dt.date.fromisoformat(value)
    except ValueError as exc:
        raise ExportValidationError(f"EXPORT_DATE_INVALID: {value}") from exc


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile_mkstemp(path)
    os.close(fd)
    temp_path = Path(temporary)
    try:
        temp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        temp_path.replace(path)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def _publish_export_pair(
    preview_path: Path,
    output_path: Path,
    manifest_path: Path,
    manifest: dict[str, Any],
) -> None:
    """Compatibility wrapper for the legacy ES workbook/manifest pair."""
    _publish_export_bundle(preview_path, output_path, manifest_path, manifest)


def _publish_export_bundle(
    preview_path: Path,
    output_path: Path,
    manifest_path: Path,
    manifest: dict[str, Any],
    *,
    repair_report_path: Path | None = None,
    repair_report: dict[str, Any] | None = None,
) -> None:
    """Atomically publish xlsx, manifest and optional Chinese repair report."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if (repair_report_path is None) != (repair_report is None):
        raise ExportValidationError("EXPORT_REPAIR_BUNDLE_INCOMPLETE")
    generated: list[tuple[Path, Path]] = [(preview_path, output_path)]
    manifest_tmp: Path | None = None
    try:
        fd, manifest_name = tempfile.mkstemp(prefix=f".{manifest_path.stem}.", suffix=".tmp", dir=output_path.parent)
        os.close(fd)
        manifest_tmp = Path(manifest_name)
        manifest_tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        generated.append((manifest_tmp, manifest_path))
        if repair_report_path is not None and repair_report is not None:
            fd, repair_name = tempfile.mkstemp(prefix=f".{repair_report_path.stem}.", suffix=".tmp", dir=output_path.parent)
            os.close(fd)
            repair_tmp = Path(repair_name)
            repair_tmp.write_text(json.dumps(repair_report, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            generated.append((repair_tmp, repair_report_path))
        backups: dict[Path, Path | None] = {}
        for _, target in generated:
            if not target.exists():
                backups[target] = None
                continue
            fd, backup_name = tempfile.mkstemp(prefix=f".{target.stem}.old.", suffix=target.suffix, dir=output_path.parent)
            os.close(fd)
            backup = Path(backup_name)
            try:
                shutil.copy2(target, backup)
            except BaseException:
                backup.unlink(missing_ok=True)
                raise
            backups[target] = backup
        replaced: list[Path] = []
        try:
            for temporary, target in generated:
                temporary.replace(target)
                replaced.append(target)
        except BaseException:
            for target in reversed(replaced):
                prior = backups[target]
                if prior is None:
                    target.unlink(missing_ok=True)
                else:
                    prior.replace(target)
            raise
    except BaseException:
        raise
    finally:
        for temporary, _ in generated:
            if temporary.exists():
                temporary.unlink()
        for backup in locals().get("backups", {}).values():
            if backup and backup.exists():
                backup.unlink()


def _sku_set_hash(skus: Iterable[str]) -> str:
    payload = "\n".join(sorted(str(sku) for sku in skus)).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _is_truthy(value: Any) -> bool:
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def tempfile_mkstemp(path: Path) -> tuple[int, str]:
    import tempfile
    return tempfile.mkstemp(prefix=f".{path.stem}.", suffix=".tmp", dir=path.parent)


def _canonical_value(value: Any) -> str | float | int | bool | None:
    if value is None:
        return None
    if isinstance(value, (bool, int, float)):
        return value
    return str(value).strip()


def _text(value: Any) -> str:
    return _clean_display_text(value) or ""


def _text_or_none(value: Any) -> str | None:
    return _clean_display_text(value) or None


def _clean_display_text(value: Any) -> str:
    """Remove parser sentinels from the export projection only.

    Raw/normalized source facts remain untouched.  A few legacy detail
    payloads serialized a missing leading value as the literal ``null`` (or
    ``undefined``), sometimes followed by a real sentence.  Exports must not
    publish that sentinel as Spanish content, but must preserve the text that
    follows it.
    """
    if value is None:
        return ""
    text = str(value).strip()
    lowered = text.casefold()
    for sentinel in ("null", "undefined"):
        if lowered == sentinel:
            return ""
        prefix = sentinel + "."
        if lowered.startswith(prefix):
            text = text[len(prefix):].lstrip()
            break
    # Historical descriptions can contain copied or malformed HTML fragments.
    # Clean only the export projection; raw/normalized evidence stays intact.
    if re.search(r"</?\w|>\s*>", text):
        text = html.unescape(text)
        def _tag_replacement(match: re.Match[str]) -> str:
            tag = match.group(0).casefold()
            return "\n" if tag.startswith(("<p", "</p", "<div", "</div", "<br")) else ""

        text = re.sub(r"<[^>]*>", _tag_replacement, text)
        text = text.replace(">", "").replace("<", "")
        text = re.sub(r"[ \t]+\n", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text
