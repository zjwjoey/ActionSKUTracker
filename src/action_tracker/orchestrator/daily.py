"""每日运行编排（规范 §55-§57）。

流程：
    sitemap + listing -> SKU Monitor -> Product Updater(可选详情) -> 变化事件
    -> 翻译 Registry queue -> QA Gate -> Snapshot + Staging -> 日报

dry-run 只做以上全部但【禁止修改 Master 与状态文件】。
"""
from __future__ import annotations

import json
import logging
import hashlib
from dataclasses import asdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from .. import state as st
from ..excel import reader as excel_reader
from ..excel.writer import RUN_LOG_HEADERS, write_master
from ..monitor import listing as listing_mod
from ..monitor.sku_monitor import run_sku_monitor
from ..monitor.sitemap import fetch_sitemap
from ..monitor.structure import discover_categories
from ..products import updater as updater_mod
from ..products.badges import build_badge_state
from ..qa.validator import run_qa
from ..services import change as change_mod
from ..services.browser import BrowserSession
from ..services.access import AccessController
from ..services.runtime import RunLock, madrid_now, observation_date
from ..services.gitutil import git_commit_info
from ..services.hashing import content_hash
from ..services.review import add_review_item
from ..snapshot import write_snapshot, write_staging
from ..translation.service import apply_zh_formal

log = logging.getLogger(__name__)

_LIGHT_FIELDS = ["current_price", "original_price", "unit_price", "discount", "raw_tags", "image_url", "spec_es", "name_es", "cat1_es", "product_url"]


def _evaluate_daily_collection_quality(cfg: Mapping[str, Any], run_id: str,
                                       run_report: dict[str, Any], *, dry_run: bool) -> None:
    """Evaluate collection quality once before the commit decision.

    SQLite modes persist the evidence before the product transaction. Dry-run
    and Excel-primary modes evaluate in memory only, so they remain write-free.
    """
    from ..data_quality.collection import CollectionConfigError, build_collection_metrics, evaluate_and_persist, evaluate_collection, load_collection_thresholds
    from ..database.integration import database_path, storage_mode

    mode = storage_mode(cfg)
    config_file = Path(cfg.get("project_root") or ".") / "config" / "data_quality.yaml"
    try:
        thresholds = load_collection_thresholds(config_file)
        if not dry_run and mode in {"SQLITE_PRIMARY", "SQLITE_SHADOW"}:
            quality = evaluate_and_persist(database_path(cfg), run_id, run_report, config=thresholds)
        else:
            history: list[Mapping[str, Any]] = []
            if mode in {"SQLITE_PRIMARY", "SQLITE_SHADOW"} and database_path(cfg).exists():
                from ..data_quality.repository import DataQualityRepository
                history = DataQualityRepository(database_path(cfg), ensure_schema=False).get_metrics()
            quality = evaluate_collection(
                run_id, build_collection_metrics(run_id, run_report), history=history,
                config=thresholds, observation_date=str(run_report.get("run_date") or "") or None,
            )
        run_report.update({
            "collection_quality_state": quality.state,
            "collection_metrics_hash": quality.metrics_hash,
            "collection_quality_blockers": list(quality.blockers),
            "collection_quality_warnings": list(quality.warnings),
            "collection_drift_issue_count": len(quality.drift_issues),
            "collection_quality_evaluations": 1,
        })
    except CollectionConfigError as exc:
        log.error("Collection Integrity configuration rejected: %s", exc)
        run_report.update({
            "collection_quality_state": "COLLECTION_BLOCKED",
            "collection_metrics_hash": None,
            "collection_quality_blockers": [exc.code],
            "collection_quality_warnings": [],
            "collection_drift_issue_count": 0,
            "collection_quality_evaluations": 1,
        })
    except Exception as exc:
        log.exception("Collection Integrity evaluation failed before commit decision")
        run_report.update({
            "collection_quality_state": "COLLECTION_BLOCKED",
            "collection_metrics_hash": None,
            "collection_quality_blockers": [f"COLLECTION_QUALITY_EVALUATION_FAILED:{type(exc).__name__}"],
            "collection_quality_warnings": [],
            "collection_drift_issue_count": 0,
            "collection_quality_evaluations": 1,
        })


def _evaluate_workflow_v2_shadow(cfg: Mapping[str, Any], run_id: str,
                                  records: list[Mapping[str, Any]],
                                  run_report: dict[str, Any]) -> None:
    """Run the opt-in, read-only Workflow V2 preflight before publication.

    The default is disabled so existing daily runs keep their established
    behavior until the gate has been enabled in configuration.  When enabled,
    the result is attached to the run evidence and a failed comparison is
    fail-closed by ``_should_commit`` for formal runs.
    """
    options = dict((cfg.get("workflow_v2") or {}).get("shadow_preflight") or {})
    if not bool(options.get("enabled", False)):
        run_report["workflow_v2_shadow"] = {"status": "DISABLED", "read_only": True}
        return
    try:
        from ..workflow_v2.shadow import audit_records_preflight

        result = audit_records_preflight(records)
        result["run_id"] = run_id
        run_report["workflow_v2_shadow"] = result
    except Exception as exc:
        run_report["workflow_v2_shadow"] = {
            "status": "BLOCKED", "run_id": run_id, "read_only": True,
            "error": f"{type(exc).__name__}: {exc}",
        }


def _merge_light(rec: dict, light: dict, skip_raw_tags: bool = False,
                 in_nuevo: bool = False, in_promo: bool = False) -> None:
    """把 listing 轻量字段合并进今日记录。

    raw_tags 特殊处理：徽章状态 = 徽章页成员集合 + 基线徽章（build_badge_state），
    不再依赖不可靠的卡片标签。可持续/折扣等仅详情页显示的徽章保留基线，避免误报
    "徽章消失"。skip_raw_tags=True 时跳过 raw_tags（该 SKU 已抓详情，详情页标签
    或 fetch_and_merge 已按成员集合设定）。价格区完整观测允许清空明确缺失的
    原价/折扣；未知观测和其他空字段不会清除历史值。更新的完整详情价格优先。
    """
    from ..services.price_evidence import merge_observed_prices, PRICE_FIELDS
    from ..services.listing_evidence import merge_listing_fields
    verified = {field: evidence["source"] for field, evidence in
                (rec.get("fact_field_provenance") or {}).items()
                if evidence.get("state") == "CURRENT_VERIFIED"}
    detail_price_authoritative = skip_raw_tags and rec.get("_price_observation_complete") is True
    if not detail_price_authoritative:
        merge_observed_prices(rec, light)
    merge_listing_fields(rec, light, verified)
    for k in _LIGHT_FIELDS:
        if k not in PRICE_FIELDS and k != "raw_tags":
            continue
        if k in PRICE_FIELDS and detail_price_authoritative:
            continue
        v = light.get(k)
        if v is None:
            continue
        if k == "raw_tags":
            if skip_raw_tags:
                continue
            rec[k] = build_badge_state(rec.get("raw_tags"), in_nuevo, in_promo)
        elif v != "":
            rec[k] = v


def _verified_fields_after_light_merge(rec: dict, light: dict | None) -> dict[str, str]:
    """Describe the observation that actually supplied each merged value."""
    from ..services.price_evidence import PRICE_FIELDS
    from ..services.listing_evidence import CANONICAL_FIELDS, matching_listing_fields
    light = light or {}
    verified = matching_listing_fields(rec, light)
    for field, evidence in (rec.get("fact_field_provenance") or {}).items():
        if evidence.get("state") != "CURRENT_VERIFIED":
            continue
        source = evidence["source"]
        if (source == "DETAIL_CURRENT_RUN" and
                (field in CANONICAL_FIELDS or
                 (field in PRICE_FIELDS and rec.get("_price_observation_complete") is True))):
            # Complete newer detail prices are protected by _merge_light.
            # Earlier Listing values must not take ownership of those facts.
            verified[field] = source
        else:
            verified.setdefault(field, source)
    return verified


def _light_dict(lp) -> dict:
    d = asdict(lp) if hasattr(lp, "__dataclass_fields__") else dict(lp)
    return {**{k: d.get(k) for k in _LIGHT_FIELDS},
            "_price_observation_complete": d.get("price_observation_complete") is True}


def _persist_fatal_run_evidence(cfg: dict[str, Any], context: dict, error: BaseException) -> None:
    """Best-effort evidence persistence which never masks the collection error."""
    finished = madrid_now().isoformat()
    report = {
        "run_id": context["run_id"], "run_date": context["run_date"],
        "business_date": context.get("business_date") or context["run_date"],
        "parent_workflow_run_id": context.get("parent_workflow_run_id"),
        "collection_run_id": context.get("collection_run_id") or context["run_id"],
        "dry_run": context["dry_run"], "started_at": context["started_at"],
        "finished_at": finished, "run_mode": "dry-run" if context["dry_run"] else "formal",
        "git_commit": git_commit_info(), "working_tree_dirty": git_commit_info().endswith("-dirty"),
        "access_state": "UNKNOWN", "observation_complete": False, "qa_state": "NOT_REACHED",
        "fatal_error": {"type": type(error).__name__, "message": str(error)},
        "cleanup_status": "lock_release_pending", "snapshot": str(context["snap_dir"]),
    }
    manifest = {"run_id": context["run_id"], "observation_date": context["run_date"],
                "started_at": context["started_at"], "finished_at": finished,
                "run_mode": report["run_mode"], "git_commit": report["git_commit"],
                "working_tree_dirty": report["working_tree_dirty"], "fatal_error": report["fatal_error"]}
    try:
        write_snapshot(cfg, context["run_date"], {"run_manifest": manifest, "run_report": report})
    except Exception:
        log.exception("secondary failure while persisting fatal run evidence")


def _finalized_run(fn):
    def wrapped(cfg: dict[str, Any], dry_run: bool = True, **kwargs):
        # The production operations wrapper owns the process lock while it
        # delegates to this established business chain.  Keep the default
        # lock behavior for direct daily-run callers, but allow one explicit
        # internal hand-off to avoid nested self-locking.
        skip_lock = bool(kwargs.pop("_skip_lock", False))
        provided_business_date = kwargs.pop("business_date", None)
        parent_workflow_run_id = kwargs.pop("workflow_run_id", None)
        start_dt = madrid_now()
        # Legacy callers resolve the Madrid date here. Workflow V2 injects
        # the date and parent run identity created by its context.
        run_date = str(provided_business_date or observation_date())
        run_id = str(parent_workflow_run_id or f"{run_date}_{start_dt.strftime('%H%M%S')}")
        paths: dict[str, Path] = cfg["paths"]
        lock = RunLock(paths["state"], stale_minutes=cfg["run"].get("lock_stale_minutes", 180))
        context = {"run_id": run_id, "run_date": run_date, "business_date": run_date,
                   "started_at": start_dt.isoformat(), "dry_run": dry_run,
                   "parent_workflow_run_id": parent_workflow_run_id,
                   "collection_run_id": run_id,
                   "snap_dir": paths["snapshots"] / run_date / run_id}
        if not skip_lock:
            lock.acquire(run_id, command="daily-run --dry-run" if dry_run else "daily-run")
        context["snap_dir"].mkdir(parents=True, exist_ok=True)
        result = None
        try:
            result = fn(cfg, dry_run=dry_run, _run_context=context, **kwargs)
        except BaseException as error:
            _persist_fatal_run_evidence(cfg, context, error)
            raise
        finally:
            if not skip_lock:
                lock.release()
            # The report is written before finally so it can survive cleanup
            # failures; now record the verified lock outcome independently.
            if result and result.get("run_report"):
                result["run_report"]["cleanup_status"] = "lock_released"
                try:
                    write_snapshot(cfg, context["run_date"], {"run_report": result["run_report"]})
                except Exception:
                    log.exception("secondary failure while recording lock release")
        return result
    return wrapped


@_finalized_run
def run_daily(
    cfg: dict[str, Any],
    dry_run: bool = True,
    fetch_details: bool | None = None,
    max_categories: int | None = None,
    max_pages: int | None = None,
    _run_context: dict | None = None,
) -> dict:
    if _run_context is None:  # Defensive: public calls always enter through the decorator.
        raise RuntimeError("run context is required")
    start_dt = datetime.fromisoformat(_run_context["started_at"])
    run_date = _run_context["run_date"]
    run_id = _run_context["run_id"]
    start_time = start_dt.strftime("%H:%M:%S")
    do_detail = fetch_details if fetch_details is not None else cfg["run"]["dry_run_fetch_details"]

    paths: dict[str, Path] = cfg["paths"]
    snap_dir = _run_context["snap_dir"]

    # ---- 基线与状态 ----
    master = paths["master"]
    from ..database.integration import database_path, storage_mode, latest_commit_id
    configured_storage_mode = storage_mode(cfg)
    expected_base_commit_id = latest_commit_id(database_path(cfg)) if configured_storage_mode == "SQLITE_PRIMARY" else None
    if configured_storage_mode == "SQLITE_PRIMARY":
        # PRIMARY reads come from the same V2 database that will receive this
        # run. Excel/CSV are compatibility projections and are not consulted
        # for business decisions in this mode.
        from ..database.repository import ProductionRepository
        repository = ProductionRepository(database_path(cfg))
        baseline = repository.load_current_products()
        fact_baseline = repository.load_product_baseline()
        for sku, detail_state in repository.load_detail_states().items():
            if sku in baseline:
                baseline[sku].update(detail_state)
            if sku in fact_baseline:
                fact_baseline[sku].update(detail_state)
        known = repository.load_known_skus()
        offline = repository.load_offline_skus()
        from ..services.listing_evidence import committed_listing_baseline
        prior_listing = committed_listing_baseline(database_path(cfg),
            expected_base_commit_id=expected_base_commit_id,
            snapshots_root=paths["snapshots"])
    else:
        baseline = excel_reader.load_current(master)
        fact_baseline = baseline
        known = st.load_known_skus(paths["state"])
        offline = st.load_offline_skus(paths["state"])
        from ..operations.file_pipeline import enabled as file_pipeline_enabled
        if file_pipeline_enabled(cfg):
            from ..services.listing_evidence import file_committed_listing_baseline
            prior_listing = file_committed_listing_baseline(cfg)
        else:
            prior_listing = {}
    trans = st.load_translation_state(paths["state"])
    log.info("baseline=%d known=%d offline=%d run_id=%s dry_run=%s", len(baseline), len(known), len(offline), run_id, dry_run)

    # ---- 采集 ----
    site = cfg["site"]
    configured_categories = site["categories"]
    special_categories = {k: v for k, v in configured_categories.items() if k in listing_mod.BADGE_ENTRY_KEYS}
    categories = {k: v for k, v in configured_categories.items() if k not in listing_mod.BADGE_ENTRY_KEYS}
    if max_categories:
        categories = dict(list(categories.items())[:max_categories])

    sitemap = None
    listing_map: dict[str, list] = {}
    today_light: dict[str, dict] = {}
    nuevo_skus: set[str] = set()
    promo_skus: set[str] = set()
    browser_blocked = False
    detail_evidence: list[dict] = []
    detail_completed_skus: list[str] = []
    site_structure = {"discovery_status": "NOT_STARTED", "fallback_used": False, "categories": []}
    access = AccessController(cooldown_seconds=cfg["browser"].get("cooldown_seconds", 60),
                              degraded_recovery_successes=cfg["browser"].get("degraded_recovery_successes", 3))
    # Keep the initial persistent context open so detail enrichment uses the same page.
    with BrowserSession(cfg["browser"], cfg["browser"].get("cookies_path"), access_controller=access,
                        keep_open=True) as browser:
        # 1. 首页建立会话
        try:
            browser.goto(site["base_url"])
            categories, site_structure = discover_categories(browser, categories)
        except Exception as e:
            log.warning("首页访问异常: %s", e)
            site_structure = {"discovery_status": "FAILED", "fallback_used": True, "categories": []}
        categories = {**categories, **special_categories}
        # 2. sitemap
        try:
            sitemap = fetch_sitemap(browser, site["sitemap_url"])
            log.info("sitemap: %d 个商品 URL", len(sitemap.skus))
        except Exception as e:
            log.error("sitemap 失败: %s", e)
            browser_blocked = True
        # 3. listing 轻量扫描（17 个入口：15 个类目 + Nuevo + Promoción semanal）
        listing_map, category_coverage = listing_mod.scan_all_categories(
            browser, categories, max_pages=max_pages, include_coverage=True)
        for cat, cat_items in listing_map.items():
            if cat == "nuevo":
                # 专属徽章页：sku 在该页 = Nuevo 徽章开启（徽章检测的权威信号）
                nuevo_skus = {str(lp.sku) for lp in cat_items}
                continue
            if cat == "promocion-semanal":
                promo_skus = {str(lp.sku) for lp in cat_items}
                continue
            # 徽章页不进 today_light：它们不是真实类目（cat1_es 不应写成 "Nuevo"），
            # 且卡片标签不可靠，徽章状态由上面的成员集合决定
            for lp in cat_items:
                previous_categories = set((today_light.get(str(lp.sku)) or {}).get("_listing_categories") or [])
                today_light[str(lp.sku)] = _light_dict(lp)
                today_light[str(lp.sku)]["_listing_categories"] = sorted(previous_categories | {lp.cat1_es})
        # 4. 详情抓取（只处理变化 SKU）
        # 需要等 SKU Monitor 出计划，但 browser 会话在此；先扫描完，稍后在同一会话内补详情。

    # ---- SKU Monitor ----
    sitemap_skus = sitemap.skus if sitemap is not None else []
    primary_coverage = {
        category: valid for category, valid in category_coverage.items()
        if category not in {listing_mod.CATEGORY_LABELS["nuevo"], listing_mod.CATEGORY_LABELS["promocion-semanal"]}
    }
    category_1_count = {
        listing_mod.CATEGORY_LABELS.get(category, category): len(items)
        for category, items in listing_map.items()
        if category not in {"nuevo", "promocion-semanal"}
    }
    # Freeze the authoritative Presence gate before Detail starts.  Detail is
    # enrichment and must never retroactively invalidate a complete listing.
    presence_access_state = access.state.value
    listing_complete = all(primary_coverage.values())
    # Sitemap is a complete product universe.  A later incomplete Listing scan
    # must not throw away an already valid Presence observation, but the run is
    # visibly downgraded and cannot claim fresh Listing fields for every SKU.
    if sitemap is not None and listing_complete and presence_access_state == "NORMAL":
        presence_mode = "FULL"
    elif sitemap is not None and cfg["qa"].get("allow_sitemap_presence_fallback", True):
        presence_mode = "SITEMAP_FALLBACK"
    else:
        presence_mode = "INCOMPLETE"
    presence_blocked = browser_blocked and presence_mode == "INCOMPLETE"
    observation_complete = presence_mode != "INCOMPLETE"
    # Reconcile obsolete routes before classification. Keep raw sitemap evidence
    # untouched and use the existing consecutive-absence rules for lifecycle.
    rejected_routes = {}
    if (presence_mode == "FULL" and primary_coverage and today_light and not dry_run
            and (cfg.get("file_pipeline") or {}).get("lite_database") is True):
        from ..monitor.availability import check_routes
        urls = updater_mod.sitemap_detail_urls(sitemap.locs)
        isolated = set(sitemap_skus) - set(today_light) - nuevo_skus - promo_skus
        rejected_routes = check_routes(browser, {k: urls[k] for k in isolated if k in urls}, access)
    statuses, today_set = run_sku_monitor(
        [k for k in sitemap_skus if k not in rejected_routes],
        today_light,
        baseline,
        known,
        cfg["lifecycle"]["offline_confirmation_runs"],
        sitemap_valid=sitemap is not None,
        category_coverage=primary_coverage,
        nuevo_skus=nuevo_skus,
        promo_skus=promo_skus,
        business_date=run_date,
        historical_identities=fact_baseline,
    )
    log.info("SKU 状态统计: %s", {s: sum(1 for x in statuses.values() if x.status == s) for s in
                                   {"NEW", "ACTIVE", "REAPPEARED", "MISSING_FIRST", "MISSING_CONTINUED", "OFFLINE", "UNKNOWN", "ABSENT"}})

    # ---- 计划更新 ----
    plans = updater_mod.plan_updates(
        statuses, fact_baseline, today_light, cfg["run"]["detail_refresh_days"],
        nuevo_skus=nuevo_skus, promo_skus=promo_skus,
        unknown_detail_budget=cfg["run"].get("detail_freshness_probe_limit", 25),
        sitemap_urls=updater_mod.sitemap_detail_urls(sitemap.locs if sitemap else []),
        listing_baseline=prior_listing)
    log.info("需要更新的 SKU: %d (原因: %s)",
             len(plans), {r: sum(1 for p in plans if p["reason"] == r) for r in {p["reason"] for p in plans}})

    # ---- 合并今日记录 ----
    updated: dict[str, dict] = {}
    # 详情抓取放回浏览器会话内
    if do_detail:
        try:
            _, updated = updater_mod.fetch_and_merge(
                browser, [p for p in plans if p["need_detail"]], fact_baseline, snap_dir,
                cfg["lifecycle"]["max_detail_retries"], nuevo_skus=nuevo_skus, promo_skus=promo_skus,
                access_controller=access, detail_evidence=detail_evidence,
                detail_completed_skus=detail_completed_skus,
                evidence_context={"run_id": run_id, "observation_date": run_date, **browser.manifest()})
        finally:
            browser.close()
    else:
        browser.close()
    # 轻量合并（无论是否抓详情都执行）：light 字段必须落到最终保存的记录上，
    # 否则 fetch_and_merge 的产物（缺 cat1_es/product_url）会盖掉 light 的类目/链接。
    # 已抓详情的 SKU 跳过 raw_tags（详情页标签权威），只补 cat1_es/product_url 等。
    detail_handled = set(updated.keys())
    for plan in plans:
        sku = plan["sku"]
        rec = updated.get(sku)
        if rec is None:
            base = fact_baseline.get(sku) or {}
            rec = dict(base)
            rec.update({"sku": sku, "canonical_id": plan["canonical_id"], "last_seen": run_date, "status": "CURRENT"})
        if plan.get("light"):
            _merge_light(rec, plan["light"], skip_raw_tags=(sku in detail_handled),
                         in_nuevo=(sku in nuevo_skus), in_promo=(sku in promo_skus))
        rec["status"] = "CURRENT"
        rec["last_seen"] = run_date
        verified = _verified_fields_after_light_merge(rec, plan.get("light"))
        rec = updater_mod.retain_historical_facts(fact_baseline.get(sku) or {}, rec,
            reappeared=plan["reason"] == "REAPPEARED", verified_fields=verified)
        updated[sku] = rec

    # ---- 变化事件 ----
    price_events, badge_events, content_events, anomalies, review_rows = [], [], [], [], []
    for sku, rec in updated.items():
        outcome = change_mod.compute_changes(
            sku, rec.get("canonical_id"), fact_baseline.get(sku), rec, run_date,
            cfg["qa"]["price_min"], cfg["qa"]["price_max"], run_id,
            first_presence=getattr(statuses.get(sku), "event", None) == "FIRST_SEEN",
        )
        price_events += outcome.price_events
        badge_events += outcome.badge_events
        content_events += outcome.content_events
        anomalies += outcome.anomalies
        review_rows += outcome.review_rows

    # ---- REVIEW_QUEUE：来源分歧（sitemap/listing 互相不一致、身份不明） ----
    for sku, s in statuses.items():
        if s.source_flag == "SITEMAP_ONLY":
            review_rows.append(add_review_item(
                run_date, sku, "SITEMAP_ONLY",
                evidence="sitemap 有、listing 无", suggested_action="核对 listing 是否漏扫或 sitemap 残留"))
        elif s.source_flag == "LISTING_ONLY":
            review_rows.append(add_review_item(
                run_date, sku, "LISTING_ONLY",
                evidence="sitemap 无、listing 有", suggested_action="确认是否为新品或列表漂移"))
        elif s.ever_seen and s.source_flag == "NONE" and s.missing_count == 0 and not s.was_yesterday:
            # 曾认识但今天/昨天均未出现且无缺失计数 → 身份不明确
            review_rows.append(add_review_item(
                run_date, sku, "UNKNOWN",
                evidence="曾认识，今天与昨天均未出现且无缺失计数",
                suggested_action="人工核对 SKU 身份/下架情况"))

    # ---- 生命周期事件（REAPPEARED 进 EVENT_HISTORY；NEW 的 FIRST_SEEN 已由 compute_changes 产生）----
    lifecycle_events = _build_lifecycle_events(statuses, run_date, run_id)
    reappeared_skus = {e["SKU"] for e in lifecycle_events}
    # 重现 SKU 的 before=None 会误判 FIRST_SEEN，剔除（首次建档不适用已下架后重现的商品）
    content_events = [e for e in content_events
                      if not (e.get("事件类型") == "FIRST_SEEN" and e.get("SKU") in reappeared_skus)]
    event_events = badge_events + content_events + lifecycle_events

    # ---- 翻译 fallback ----
    translation_updates = []
    for sku, rec in updated.items():
        before_zh = rec.get("name_zh")
        # Formal daily chain never persists Spanish text as approved Chinese;
        # missing fields remain PENDING and are queued by the registry stage.
        rec = apply_zh_formal(rec)
        updated[sku] = rec
        if rec.get("translation_status") in ("FALLBACK_ES", "OK"):
            pass
        if before_zh != rec.get("name_zh") or not before_zh:
            translation_updates.append({"sku": sku, "canonical_id": rec.get("canonical_id"),
                                        "translation_status": rec.get("translation_status"), "date": run_date})

    # ---- 今日 CURRENT 记录（仅本轮 Presence）----
    # CURRENT is an authoritative Presence product: only SKUs observed in
    # this run belong here. Missing candidates remain in known_skus.csv until
    # the offline threshold is reached, but are not mixed into CURRENT.
    today_records = _build_current_records(
        fact_baseline, updated, statuses, today_set, run_date)
    # Snapshot-level field provenance. Partial Detail is explicit and never
    # presented as freshly collected data.
    detail_plan_skus = {p["sku"] for p in plans if p["need_detail"]}
    completed_detail_set = set(detail_completed_skus)
    for sku, rec in today_records.items():
        stat = statuses.get(sku)
        if not rec.get("fact_field_provenance"):
            verified = _verified_fields_after_light_merge(rec, today_light.get(sku))
            rec.update(updater_mod.retain_historical_facts(fact_baseline.get(sku) or {}, rec,
                reappeared=getattr(stat, "status", "") == "REAPPEARED", verified_fields=verified))
        rec["presence_source"] = getattr(stat, "source_flag", "BASELINE") if stat else "BASELINE"
        rec["listing_fields_source"] = "LISTING_CURRENT_RUN" if sku in today_light else "BASELINE"
        if sku in completed_detail_set:
            rec["detail_status"] = "COMPLETE"
            rec["detail_fields_source"] = "DETAIL_CURRENT_RUN"
            rec["detail_last_success_at"] = rec.get("_detail_collected_at") or datetime.now(timezone.utc).isoformat()
        elif sku in detail_plan_skus:
            old = fact_baseline.get(sku) or {}
            has_old_detail = bool(old.get("desc_es") or old.get("details_es") or old.get("spec_es"))
            rec["detail_status"] = "ACCESS_INTERRUPTED" if access.state.value != "NORMAL" else "PENDING"
            rec["detail_fields_source"] = "BASELINE" if has_old_detail else "PENDING"
        else:
            rec["detail_status"] = "NOT_REQUIRED"
            rec["detail_fields_source"] = "BASELINE"

    # ---- QA ----
    products_for_qa = list(today_records.values())
    counts = _counts(statuses, today_set, sitemap, listing_map, price_events, badge_events, content_events, anomalies)
    qa = run_qa(
        cfg,
        yesterday_total=len(baseline),
        today_total=len(today_set),
        sitemap_count=len(sitemap_skus),
        listing_count=len(today_light),
        new_count=counts["new"],
        missing_count=counts["missing"],
        price_up=counts["price_up"],
        price_down=counts["price_down"],
        anomaly_count=len(anomalies),
        price_anomalies=anomalies,
        products=products_for_qa,
        blocked=presence_blocked,
        observation_valid=observation_complete,
        category_coverage=primary_coverage,
        access_state=presence_access_state,
        detail_access_state=access.state.value,
        presence_mode=presence_mode,
    )
    log.info("QA: state=%s passed=%s", qa.state, qa.passed)

    # ---- Snapshot + Staging ----
    sku_delta_rows = [{
        "sku": s.sku, "canonical_id": s.canonical_id, "status": s.status,
        "source_flag": s.source_flag, "event": s.event or "", "missing_count": s.missing_count,
        "identity_source": s.identity_source,
    } for s in statuses.values()]
    run_report = _run_report(cfg, run_id, run_date, dry_run, len(baseline), len(today_set), statuses,
                             price_events, badge_events, content_events, anomalies, qa, snap_dir,
                             observation_complete, primary_coverage,
                             detail_planned=len([p for p in plans if p["need_detail"]]),
                             detail_completed=len(detail_completed_skus), detail_evidence=detail_evidence,
                             access_state=access.state.value, access_report=access.report(),
                             presence_access_state=presence_access_state,
                             presence_mode=presence_mode,
                             category_1_count=category_1_count,
                             sitemap_count=len(sitemap_skus), listing_count=len(today_light),
                             sitemap_only=len(set(sitemap_skus) - set(today_light)),
                             listing_only=len(set(today_light) - set(sitemap_skus)),
                             both_sources=len(set(sitemap_skus) & set(today_light)))
    if rejected_routes:
        run_report["excluded_warning_routes"] = rejected_routes
        run_report["raw_union_count"] = len(set(sitemap_skus) | set(today_light))
    # Evaluate Collection Integrity before snapshot and commit decision. This
    # result is passed through the report and bundle; the writer validates it
    # but does not recalculate it.
    from ..qa.validator import trusted_field_scope
    run_report['commit_scope'] = 'FULL_OBSERVATION'
    run_report['parent_workflow_run_id'] = _run_context.get('parent_workflow_run_id')
    run_report['collection_run_id'] = run_id
    run_report['trusted_field_scope'] = trusted_field_scope(
        products_for_qa, qa, run_id=run_id, business_date=run_date)
    _evaluate_workflow_v2_shadow(cfg, run_id, products_for_qa, run_report)
    _evaluate_daily_collection_quality(cfg, run_id, run_report, dry_run=dry_run)
    from ..services.listing_evidence import listing_evidence
    run_report["listing_field_evidence"] = listing_evidence(today_light,
        run_id=run_id, business_date=run_date, canonical_records=today_records,
        completed_detail_skus=completed_detail_set, previous=prior_listing)
    run_report["listing_comparison"] = {
        "known_skus": sum((prior_listing.get(sku) or {}).get("_listing_evidence_confidence")
                          == "COMMITTED_HASH_BOUND" for sku in today_light),
        "unknown_skus": sum((prior_listing.get(sku) or {}).get("_listing_evidence_confidence")
                            != "COMMITTED_HASH_BOUND" for sku in today_light),
        "legacy_matched_skus": sum((prior_listing.get(sku) or {}).get("_listing_evidence_confidence")
                                   == "LEGACY_MATCHED" for sku in today_light),
        "unknown_probe_count": sum(p["reason"] == "LISTING_BASELINE_UNKNOWN" for p in plans),
        "changed_skus": sum(bool(p.get("listing_changed_fields")) for p in plans)}
    run_report["listing_comparison"]["pending_confirmation_skus"] = sum(
        bool(row["_canonical_confirmation_pending"])
        for row in run_report["listing_field_evidence"]["rows"])
    run_report["historical_identity_reused"] = sum(
        s.identity_source == "PRODUCT_HISTORY_WITHOUT_LIFECYCLE" for s in statuses.values())
    data = {
        "sitemap_raw_xml": sitemap.raw_xml if sitemap is not None else "",
        "sitemap_skus": sitemap_skus,
        "listing_raw": {cat: [asdict(lp) for lp in items] for cat, items in listing_map.items()},
        "listing_products": [{"sku": k, **{f: v for f, v in v.items() if f in _LIGHT_FIELDS or f == "_price_observation_complete"}} for k, v in today_light.items()],
        "products_normalized": [{"sku": k, **{f: v for f, v in v.items()}} for k, v in today_records.items()],
        "sku_delta": sku_delta_rows,
        "presence_evidence": [{"sku": s.sku, "source_flag": s.source_flag,
                                 "sitemap_present": s.sitemap_present or s.sku in rejected_routes, "listing_present": s.listing_present,
                                 "nuevo_present": s.nuevo_present, "promotion_present": s.promotion_present,
                                 "observation_valid": s.observation_valid} for s in statuses.values()],
        "coverage": primary_coverage,
        "category_1_count": category_1_count,
        "site_structure": {**site_structure, "run_id": run_id, "observation_date": run_date,
                           "access_state": str(access.state), "access_events": access.events, **access.report()},
        "run_manifest": {
            "run_id": run_id, "observation_date": run_date, "started_at": start_dt.isoformat(),
            "git_commit": git_commit_info(), "working_tree_dirty": git_commit_info().endswith("-dirty"),
            "config_hash": hashlib.sha256((cfg["project_root"] / "config" / "settings.yaml").read_bytes()).hexdigest(),
            "presence_access_state": presence_access_state,
            "detail_access_state": access.state.value,
            "access_state": access.state.value,
            **access.report(),
            **browser.manifest(),
        },
        "detail_evidence": detail_evidence,
        "product_updates": [{"sku": p["sku"], "reason": p["reason"], "canonical_id": p["canonical_id"],
                             "need_detail": p["need_detail"]} for p in plans],
        "translation_updates": translation_updates,
        "qa_report": qa.to_dict(),
        "run_report": run_report,
    }
    snapshot_dir = write_snapshot(cfg, run_date, data)
    stage_data = {
        "sku_changes": sku_delta_rows,
        "product_changes": [{"sku": p["sku"], "reason": p["reason"], "canonical_id": p["canonical_id"],
                            "need_detail": p["need_detail"]} for p in plans],
        "price_changes": price_events,
        "translation_changes": translation_updates,
        "event_changes": event_events,
        "presence_evidence": data["presence_evidence"],
        "lifecycle_changes": sku_delta_rows,
    }
    write_staging(cfg, run_id, stage_data, snapshot_dir=snapshot_dir)
    # ---- 正式提交（只发生在 非 dry-run 且 QA PASS；否则 Master/known_skus/offline_skus 一律不动）----
    commit_status = "DRY_RUN"
    sqlite_diagnostics: dict[str, Any] = {
        "mode": str((cfg.get("storage") or {}).get("mode") or "EXCEL_PRIMARY").upper(),
        "status": "NOT_USED",
    }
    if not dry_run:
        if _should_commit(dry_run=dry_run, qa_passed=qa.passed, access_state=presence_access_state,
                          qa_state=qa.state, collection_quality_state=run_report.get("collection_quality_state"),
                          collection_quality_override=bool(run_report.get("collection_quality_override", False)),
                          collection_quality_override_evidence=run_report.get("collection_quality_override_evidence"),
                          workflow_v2_shadow_state=(run_report.get("workflow_v2_shadow") or {}).get("status"),
                          requires_collection_integrity=True):
            run_log_row = _run_log_row(run_id, run_date, start_time, counts, qa, dry_run,
                                       sitemap_count=len(sitemap_skus), listing_count=len(today_light))
            commit_status = _commit_phase(
                cfg, statuses=statuses, known=known, run_date=run_date, run_id=run_id,
                offline_runs=cfg["lifecycle"]["offline_confirmation_runs"],
                today_records=today_records, price_events=price_events, event_events=event_events,
                run_log_row=run_log_row, review_rows=review_rows,
                baseline=fact_baseline, today_set=today_set, observation_complete=observation_complete,
                snapshot_path=snap_dir, sqlite_diagnostics=sqlite_diagnostics, run_report=run_report,
                expected_base_commit_id=expected_base_commit_id, enforce_expected_base=(configured_storage_mode == "SQLITE_PRIMARY"))
        else:
            from ..qa.validator import validate_trusted_field_scope
            field_ready = (configured_storage_mode == 'SQLITE_PRIMARY'
                and str((run_report.get('workflow_v2_shadow') or {}).get('status') or 'DISABLED').upper() in {'DISABLED', 'PASS'}
                and validate_trusted_field_scope(run_report.get('trusted_field_scope'),
                                                run_id=run_id, business_date=run_date))
            if field_ready:
                run_report['commit_scope'] = 'POSITIVE_FACTS_ONLY'
                run_log_row = _run_log_row(run_id, run_date, start_time, counts, qa, dry_run,
                                           sitemap_count=len(sitemap_skus), listing_count=len(today_light))
                commit_status = _commit_phase(
                    cfg, statuses=statuses, known=known, run_date=run_date, run_id=run_id,
                    offline_runs=cfg['lifecycle']['offline_confirmation_runs'],
                    today_records=today_records, price_events=price_events, event_events=event_events,
                    run_log_row=run_log_row, review_rows=review_rows, baseline=fact_baseline,
                    today_set=today_set, observation_complete=False, snapshot_path=snap_dir,
                    sqlite_diagnostics=sqlite_diagnostics, run_report=run_report,
                    expected_base_commit_id=expected_base_commit_id, enforce_expected_base=True)
            else:
                commit_status = 'FIELD_SCOPE_NOT_VERIFIED'
            shadow_status = str((run_report.get("workflow_v2_shadow") or {}).get("status") or "").upper()
            if not field_ready:
                commit_status = (
                "WORKFLOW_V2_SHADOW_BLOCKED" if shadow_status == "BLOCKED"
                else "COLLECTION_BLOCKED" if str(run_report.get("collection_quality_state") or "").upper() == "COLLECTION_BLOCKED"
                else "QA_FAIL"
                )
            if field_ready:
                log.warning('Presence remains blocked (%s); bounded field commit status=%s', qa.state, commit_status)
            else:
                log.error("QA 未通过（%s），禁止写 Master / known_skus / offline_skus", qa.state)

    run_report["commit_status"] = commit_status
    run_report["sqlite"] = sqlite_diagnostics
    run_report["business_date"] = run_date
    run_report["parent_workflow_run_id"] = _run_context.get("parent_workflow_run_id")
    run_report["collection_run_id"] = _run_context.get("collection_run_id") or run_id
    run_report["finished_at"] = madrid_now().isoformat()
    run_report["cleanup_status"] = "lock_release_pending"
    # Commit status and completion time are produced after the main snapshot.
    # Rewrite this small, atomic report independently of QA outcome.
    write_snapshot(cfg, run_date, {"run_report": run_report})
    _print_report(run_report, qa)
    return {"run_id": run_id, "run_date": run_date, "business_date": run_date,
            "parent_workflow_run_id": _run_context.get("parent_workflow_run_id"),
            "collection_run_id": _run_context.get("collection_run_id") or run_id,
            "run_report": run_report, "qa": qa.to_dict(),
            "commit_status": commit_status, "commit_id": sqlite_diagnostics.get("commit_id"),
            "registry": sqlite_diagnostics.get("translation_registry") or {},
            "snapshot_dir": str(snap_dir)}


def _build_current_records(
    baseline: dict[str, dict],
    updated: dict[str, dict],
    statuses: dict,
    today_set: set[str],
    run_date: str,
) -> dict[str, dict]:
    """Build the authoritative CURRENT dataset from today's Presence set."""
    current: dict[str, dict] = {
        sku: dict(rec) for sku, rec in baseline.items() if sku in today_set
    }
    for sku, rec in updated.items():
        if sku in today_set:
            current[sku] = dict(rec)
    for sku in sorted(today_set):
        stat = statuses.get(sku)
        rec = current.setdefault(sku, {
            "sku": sku,
            "canonical_id": getattr(stat, "canonical_id", f"ACT{sku.zfill(7)}"),
        })
        rec["status"] = "CURRENT"
        rec["last_seen"] = run_date
        rec["missing_count"] = 0
        if not rec.get("first_seen"):
            rec["first_seen"] = getattr(stat, "first_seen", None) or run_date
    return current


def _content_change_count(content_events) -> int:
    """FIRST_SEEN belongs to lifecycle counts, never CONTENT_CHANGE."""
    return sum(1 for event in content_events if event.get("事件类型") == "CONTENT_CHANGE")


def _counts(statuses, today_set, sitemap, listing_map, price_events, badge_events, content_events, anomalies) -> dict:
    st_map = {s.status: s for s in statuses.values()}
    return {
        "active": sum(1 for s in statuses.values() if s.status == "ACTIVE"),
        "new": sum(1 for s in statuses.values() if s.status == "NEW"),
        "reappeared": sum(1 for s in statuses.values() if s.status == "REAPPEARED"),
        "missing": sum(1 for s in statuses.values() if s.status in ("MISSING_FIRST", "MISSING_CONTINUED")),
        "missing_first": sum(1 for s in statuses.values() if s.status == "MISSING_FIRST"),
        "missing_continued": sum(1 for s in statuses.values() if s.status == "MISSING_CONTINUED"),
        "offline": sum(1 for s in statuses.values() if s.status == "OFFLINE"),
        "unknown": sum(1 for s in statuses.values() if s.status == "UNKNOWN"),
        "price_up": sum(1 for e in price_events if e.get("变化类型") == "UP"),
        "price_down": sum(1 for e in price_events if e.get("变化类型") == "DOWN"),
        "promo_start": sum(1 for e in badge_events if e.get("事件类型") == "PROMO_START"),
        "promo_end": sum(1 for e in badge_events if e.get("事件类型") == "PROMO_END"),
        "new_badge_on": sum(1 for e in badge_events if e.get("事件类型") == "ACTION_NEW_BADGE_ON"),
        "new_badge_off": sum(1 for e in badge_events if e.get("事件类型") == "ACTION_NEW_BADGE_OFF"),
        "content_change": _content_change_count(content_events),
        "anomalies": len(anomalies),
    }


def _run_log_row(run_id, run_date, start_time, counts: dict, qa, dry_run: bool,
                 sitemap_count: int, listing_count: int) -> dict:
    """构造 05_RUN_LOG 一行，key 与 RUN_LOG_HEADERS 一致（writer 按表头取值）。"""
    end_time = datetime.now().strftime("%H:%M:%S")
    return {
        "Run ID": run_id,
        "运行日期": run_date,
        "开始时间": start_time,
        "结束时间": end_time,
        "Git Commit": git_commit_info(),
        "Sitemap SKU数": sitemap_count,
        "Listing SKU数": listing_count,
        "ACTIVE": counts["active"],
        "NEW": counts["new"],
        "REAPPEARED": counts["reappeared"],
        "MISSING_FIRST": counts["missing_first"],
        "MISSING_CONTINUED": counts["missing_continued"],
        "OFFLINE": counts["offline"],
        "PRICE_UP": counts["price_up"],
        "PRICE_DOWN": counts["price_down"],
        "PROMO_START": counts["promo_start"],
        "PROMO_END": counts["promo_end"],
        "NEW_BADGE_ON": counts["new_badge_on"],
        "NEW_BADGE_OFF": counts["new_badge_off"],
        "CONTENT_CHANGE": counts["content_change"],
        "异常数量": counts["anomalies"],
        "QA状态": qa.state,
        "运行状态": "SUCCESS" if qa.passed else "QA_FAIL",
        "备注": "dry-run" if dry_run else "正式写库",
    }


def _run_report(cfg, run_id, run_date, dry_run, yesterday, today, statuses,
                price_events, badge_events, content_events, anomalies, qa, snap_dir,
                observation_complete: bool, category_coverage: dict[str, bool],
                detail_planned: int = 0, detail_completed: int = 0,
                detail_evidence: list[dict] | None = None, access_state: str = "NORMAL",
                access_report: dict | None = None, presence_access_state: str = "NORMAL",
                presence_mode: str = "FULL",
                category_1_count: dict[str, int] | None = None,
                sitemap_count: int = 0, listing_count: int = 0,
                sitemap_only: int = 0, listing_only: int = 0, both_sources: int = 0) -> dict:
    from .. import __version__
    detail_evidence = detail_evidence or []
    blocked = next((x for x in detail_evidence if x.get("error_type") == "DETAIL_BLOCKED"), None)
    if detail_planned == 0:
        detail_status = "NOT_REQUIRED"
    elif detail_completed == detail_planned and access_state == "NORMAL":
        detail_status = "COMPLETE"
    elif access_state != "NORMAL":
        detail_status = "ACCESS_INTERRUPTED"
    else:
        detail_status = "INCOMPLETE"
    return {
        "run_id": run_id,
        "run_date": run_date,
        "dry_run": dry_run,
        "version": __version__,
        "yesterday_current": yesterday,
        "today_sku": today,
        "sitemap_sku_count": sitemap_count,
        "listing_sku_count": listing_count,
        "union_present_sku_count": today,
        "sitemap_only_count": sitemap_only,
        "listing_only_count": listing_only,
        "both_sources_count": both_sources,
        "new": sum(1 for s in statuses.values() if s.status == "NEW"),
        "reappeared": sum(1 for s in statuses.values() if s.status == "REAPPEARED"),
        "missing_first": sum(1 for s in statuses.values() if s.status == "MISSING_FIRST"),
        "missing_continued": sum(1 for s in statuses.values() if s.status == "MISSING_CONTINUED"),
        "offline": sum(1 for s in statuses.values() if s.status == "OFFLINE"),
        "unknown": sum(1 for s in statuses.values() if s.status == "UNKNOWN"),
        "observation_complete": observation_complete,
        "presence_mode": presence_mode,
        "category_coverage": category_coverage,
        "category_1_count": dict(category_1_count or {}),
        "detail_planned": detail_planned,
        "detail_completed": detail_completed,
        "detail_incomplete": max(0, detail_planned - detail_completed),
        "detail_status": detail_status,
        "detail_skipped_due_block": blocked.get("skipped_count", 0) if blocked else 0,
        "detail_blocked_at_sku": blocked.get("sku") if blocked else None,
        "blocked_stage": "PRODUCT_DETAIL" if blocked else None,
        "presence_access_state": presence_access_state,
        "detail_access_state": access_state,
        "access_state": access_state,
        **(access_report or {}),
        "price_up": sum(1 for e in price_events if e.get("变化类型") == "UP"),
        "price_down": sum(1 for e in price_events if e.get("变化类型") == "DOWN"),
        "promo_start": sum(1 for e in badge_events if e.get("事件类型") == "PROMO_START"),
        "promo_end": sum(1 for e in badge_events if e.get("事件类型") == "PROMO_END"),
        "new_badge_on": sum(1 for e in badge_events if e.get("事件类型") == "ACTION_NEW_BADGE_ON"),
        "new_badge_off": sum(1 for e in badge_events if e.get("事件类型") == "ACTION_NEW_BADGE_OFF"),
        "content_change": _content_change_count(content_events),
        "anomalies": len(anomalies),
        "qa_state": qa.state,
        "qa_issues": qa.issues,
        "master": str(cfg["paths"]["master"]),
        "snapshot": str(snap_dir),
    }


def _build_lifecycle_events(statuses: dict, run_date: str, run_id: str) -> list[dict]:
    """REAPPEARED 等生命周期事件（进 04_EVENT_HISTORY，key 与 EVENT_HISTORY_HEADERS 对齐）。

    NEW 的 FIRST_SEEN 由 compute_changes 产生；这里只补 REPEARED（MISSING/OFFLINE 后重现）。
    旧值取上一有效生命周期状态（MISSING/OFFLINE），新值 ACTIVE；记录缺失时默认 OFFLINE。
    """
    events = []
    for sku, s in statuses.items():
        if getattr(s, "event", None) == "REAPPEARED":
            old = getattr(s, "previous_status", "") or "OFFLINE"
            events.append({
                "Canonical_ID": s.canonical_id, "SKU": sku, "日期": run_date,
                "事件类型": "REAPPEARED", "旧值": old, "新值": "ACTIVE",
                "来源文件": "Action_Master.xlsx", "备注": run_id or "daily-run",
            })
    return events


def _should_commit(dry_run: bool, qa_passed: bool, access_state: str = "NORMAL", qa_state: str = "PASS",
                   collection_quality_state: str | None = None, collection_quality_override: bool = False,
                   requires_collection_integrity: bool = False,
                   collection_quality_override_evidence: Mapping[str, Any] | None = None,
                   workflow_v2_shadow_state: str | None = None) -> bool:
    """提交门禁：QA、质量与可选 Workflow V2 Shadow 均通过才可提交。"""
    access_ok = access_state == "NORMAL" or qa_state == "PASS_PRESENCE_ONLY"
    quality = str(collection_quality_state or "").upper()
    from ..data_quality.collection.gates import collection_commit_allowed
    evidence = dict(collection_quality_override_evidence or {})
    quality_ok = collection_commit_allowed(
        quality, override=collection_quality_override,
        override_evidence=evidence,
        run_id=str(evidence.get("run_id") or "") or None,
        metrics_hash=str(evidence.get("metrics_hash") or "") or None,
        requires_collection_integrity=requires_collection_integrity,
    )
    shadow_state = str(workflow_v2_shadow_state or "DISABLED").upper()
    shadow_ok = shadow_state in {"DISABLED", "PASS"}
    return (not dry_run) and qa_passed and access_ok and quality_ok and shadow_ok


def _commit_phase(
    cfg,
    *,
    statuses: dict,
    known: dict,
    run_date: str,
    run_id: str,
    offline_runs: int,
    today_records: dict,
    price_events: list[dict],
    event_events: list[dict],
    run_log_row: dict,
    review_rows: list[dict],
    run_report: Mapping[str, Any] | None = None,
    baseline: dict[str, dict] | None = None,
    today_set: set[str] | None = None,
    observation_complete: bool = True,
    snapshot_path: Path | None = None,
    sqlite_diagnostics: dict[str, Any] | None = None,
    expected_base_commit_id: str | None = None,
    enforce_expected_base: bool = False,
) -> str:
    """QA PASS 后的统一提交：known_skus + Master 先各自暂存验证，再原子替换，最后重生成 offline_skus。

    返回 FULL_COMMIT / PARTIAL_COMMIT / STATE_WRITE_FAILED。
    任一暂存失败则什么都不提交（正式文件保持原样）。
    """
    from .. import state as st
    from ..excel.writer import commit_master, stage_master
    from ..database.integration import acknowledge_compatibility_exports, build_daily_bundle, commit_daily_bundle, storage_mode, database_path

    state_dir = cfg["paths"]["state"]
    master = cfg["paths"]["master"]
    mode = storage_mode(cfg)
    diagnostics = sqlite_diagnostics if sqlite_diagnostics is not None else {}
    diagnostics.setdefault("mode", mode)
    baseline = baseline or {}
    today_set = today_set or set(today_records)
    if (run_report or {}).get('commit_scope') == 'POSITIVE_FACTS_ONLY':
        if mode != 'SQLITE_PRIMARY':
            return 'FIELD_SCOPE_REQUIRES_SQLITE_PRIMARY'
        try:
            from dataclasses import replace
            from ..database.integration import regenerate_compatibility_exports
            from ..operations.registry import committed_atomic_registry_status, committed_registry_records, record_registry_status
            from ..localization.registry.repository import LocalizationRegistry
            bundle = build_daily_bundle(
                run_id=run_id, observation_date=run_date, qa_state=run_log_row['QA状态'],
                today_records=today_records, baseline=baseline, statuses=statuses, known=known,
                transition={}, today_set=today_set, observation_complete=False,
                price_events=price_events, event_events=event_events, review_rows=review_rows,
                run_record={**dict(run_report), 'dry_run': False, 'run_log': run_log_row},
                snapshot_path=snapshot_path)
            if enforce_expected_base:
                bundle = replace(bundle, base_commit_id=expected_base_commit_id or '', bundle_hash=None)
            commit_id = commit_daily_bundle(cfg, bundle)
            diagnostics.update(status='COMMITTED', commit_id=commit_id, commit_scope='POSITIVE_FACTS_ONLY')
        except Exception as exc:
            diagnostics.update(status='FAILED', error=f'{type(exc).__name__}: {exc}')
            return 'DB_COMMIT_FAILED'
        if bool((cfg.get('localization') or {}).get('registry_enabled', True)):
            registry = None
            try:
                if (cfg.get("sqlite_backup_v1") or {}).get("exact_daily_replay") is True:
                    result = committed_atomic_registry_status(cfg, source_run_id=run_id,
                        fact_commit_id=commit_id, business_date=run_date)
                else:
                    records = committed_registry_records(cfg, source_run_id=run_id,
                        fact_commit_id=commit_id, business_date=run_date)
                    registry = LocalizationRegistry(database_path(cfg), role='PRIMARY')
                    result = {**registry.ingest_records(records, source_run_id=run_id, observed_at=run_date), 'status': 'SUCCESS'}
            except Exception as exc:
                result = {'status': 'FAILED', 'error': f'{type(exc).__name__}: {exc}'}
            finally:
                if registry is not None:
                    registry.close()
            try:
                diagnostics['translation_registry'] = record_registry_status(cfg,
                    source_run_id=run_id, fact_commit_id=commit_id, business_date=run_date, result=result)
            except Exception as exc:
                diagnostics['translation_registry'] = {'status': 'FAILED', 'retryable': True,
                    'error': f'REGISTRY_STATUS_PERSIST_FAILED:{exc}'}
        try:
            diagnostics['export_sync'] = regenerate_compatibility_exports(cfg, commit_id)
            if diagnostics['export_sync'].get('status') != 'SUCCESS':
                return 'FIELDS_COMMITTED_EXPORT_PENDING'
        except Exception as exc:
            diagnostics['export_sync'] = {'status': 'PENDING', 'error': f'{type(exc).__name__}: {exc}'}
            return 'FIELDS_COMMITTED_EXPORT_PENDING'
        return 'FIELDS_COMMITTED'
    # 1) 计算新状态并暂存 known_skus（失败则不触碰 Master）
    try:
        transition = st.apply_state_transition(known, statuses, run_date, run_id, offline_runs)
        known_tmp, known_path = st.stage_known_skus(state_dir, transition["known"])
    except Exception as e:
        log.error("STATE_WRITE_FAILED: known_skus 计算/暂存失败 %s", e)
        return "STATE_WRITE_FAILED"
    # Build the exact same immutable payload for SQLite. PRIMARY commits it
    # before compatibility files; SHADOW commits it after the existing Excel
    # path. EXCEL_PRIMARY intentionally does not touch the database.
    sqlite_bundle = None
    if mode in {"SQLITE_SHADOW", "SQLITE_PRIMARY"}:
        try:
            sqlite_bundle = build_daily_bundle(
                run_id=run_id, observation_date=run_date, qa_state=run_log_row.get("QA状态", "PASS"),
                today_records=today_records, baseline=baseline, statuses=statuses, known=known,
                transition=transition, today_set=today_set, observation_complete=observation_complete,
                price_events=price_events, event_events=event_events, review_rows=review_rows,
                run_record={**dict(run_report or {}), "dry_run": False,
                            "started_at": run_log_row.get("开始时间"),
                            "finished_at": run_log_row.get("结束时间"), "run_log": run_log_row},
                snapshot_path=snapshot_path,
            )
            if mode == "SQLITE_PRIMARY":
                if enforce_expected_base:
                    from dataclasses import replace
                    # Freeze the head captured before reading lifecycle and facts.
                    # Empty initial databases use the writer's explicit empty-head sentinel.
                    sqlite_bundle = replace(sqlite_bundle, base_commit_id=expected_base_commit_id or "", bundle_hash=None)
                diagnostics["status"] = "COMMITTING"
                diagnostics["commit_id"] = commit_daily_bundle(cfg, sqlite_bundle, mode=mode)
                diagnostics["status"] = "COMMITTED"
        except Exception as e:
            diagnostics.update({"status": "FAILED", "error": f"{type(e).__name__}: {e}"})
            log.error("SQLite %s 提交失败: %s", mode, e)
            if mode == "SQLITE_PRIMARY":
                known_tmp.unlink(missing_ok=True)
                return "DB_COMMIT_FAILED"
    # In PRIMARY mode the compatibility files must be projected from the
    # committed SQLite head, never from the pre-commit in-memory payload.  This
    # keeps Excel/CSV as a verifiable compatibility view of the DB source of
    # truth and makes a partial in-memory result impossible to publish.
    projection_records = today_records
    projection_offline = transition["offline"]
    if mode == "SQLITE_PRIMARY" and sqlite_bundle is not None:
        try:
            from ..database.integration import database_path
            from ..database.repository import ProductionRepository

            repository = ProductionRepository(database_path(cfg))
            projection_records = {
                str(record.get("sku")): record
                for record in repository.load_current_export_records()
                if str(record.get("sku") or "").strip()
            }
            projection_known = repository.load_known_skus()
            projection_offline = repository.load_offline_skus()
            # Replace the already staged state temp with the committed DB
            # projection before any compatibility file is replaced.
            known_tmp.unlink(missing_ok=True)
            known_tmp, known_path = st.stage_known_skus(state_dir, projection_known)
        except Exception as e:
            known_tmp.unlink(missing_ok=True)
            diagnostics.update({"status": "FAILED", "error": f"{type(e).__name__}: {e}"})
            log.error("SQLite PRIMARY 兼容投影读取失败: %s", e)
            return "DB_PROJECTION_FAILED"
    # 2) 暂存 Master（内部完成备份 + 旧表迁移 + 验证）
    try:
        master_tmp = stage_master(
            cfg, updated_records=projection_records, price_events=price_events,
            event_events=event_events, run_log_row=run_log_row, review_rows=review_rows,
            compatibility_projection=(mode == "SQLITE_PRIMARY"))
    except Exception as e:
        known_tmp.unlink(missing_ok=True)
        log.error("STATE_WRITE_FAILED: Master 暂存失败 %s", e)
        return "STATE_WRITE_FAILED"
    # 3) 统一提交 Master + known_skus
    try:
        commit_master(master_tmp, master, compatibility_projection=(mode == "SQLITE_PRIMARY"))
        st.commit_state_file(known_tmp, known_path)
    except Exception as e:
        log.error("PARTIAL_COMMIT: 提交中途失败 %s（Master 或 known_skus 可能已替换，见备份）", e)
        return "PARTIAL_COMMIT"
    # 4) 由 known_skus 重生成 offline_skus（原子写）
    try:
        st.save_offline_skus(state_dir, projection_offline)
    except Exception as e:
        log.error("STATE_WRITE_FAILED: offline_skus 重生成失败 %s", e)
        return "STATE_WRITE_FAILED"
    if mode == "SQLITE_SHADOW" and sqlite_bundle is not None:
        try:
            diagnostics["status"] = "COMMITTING"
            diagnostics["commit_id"] = commit_daily_bundle(cfg, sqlite_bundle, mode=mode)
            diagnostics["status"] = "COMMITTED"
            # Official facts are committed first.  Registry ingestion is a
            # separate, idempotent shadow step; a provider/registry problem
            # must never roll back the Presence commit.
            if bool((cfg.get("localization") or {}).get("registry_enabled", True)):
                try:
                    from ..localization.registry.repository import LocalizationRegistry
                    registry_result = LocalizationRegistry(database_path(cfg), role="SHADOW").ingest_records(
                        today_records.values(), source_run_id=run_id, observed_at=run_date)
                    diagnostics["translation_registry"] = {**registry_result, "production_writes": False}
                except Exception as exc:
                    diagnostics["translation_registry"] = {"status": "FAILED", "error": f"{type(exc).__name__}: {exc}"}
            diagnostics["export_sync"] = acknowledge_compatibility_exports(cfg, diagnostics["commit_id"])
        except Exception as e:
            # Shadow is deliberately non-blocking: Excel/CSV remain the
            # production result and the failure is retained in run evidence.
            diagnostics.update({"status": "FAILED", "error": f"{type(e).__name__}: {e}"})
            log.error("SQLite SHADOW 提交失败（不影响 Excel 主链）: %s", e)
    if mode == "SQLITE_PRIMARY" and diagnostics.get("commit_id"):
        if bool((cfg.get("localization") or {}).get("registry_enabled", True)):
            registry = None
            try:
                from ..localization.registry.repository import LocalizationRegistry
                from ..operations.registry import committed_atomic_registry_status, committed_registry_records
                if (cfg.get("sqlite_backup_v1") or {}).get("exact_daily_replay") is True:
                    diagnostics["translation_registry"] = committed_atomic_registry_status(cfg, source_run_id=run_id,
                        fact_commit_id=diagnostics["commit_id"], business_date=run_date)
                else:
                    records = committed_registry_records(cfg, source_run_id=run_id,
                        fact_commit_id=diagnostics['commit_id'], business_date=run_date)
                    registry = LocalizationRegistry(database_path(cfg), role='PRIMARY')
                    registry_result = registry.ingest_records(records, source_run_id=run_id, observed_at=run_date)
                    diagnostics["translation_registry"] = {**registry_result, "status": "SUCCESS", "production_writes": False}
            except Exception as exc:
                diagnostics["translation_registry"] = {"status": "FAILED", "error": f"{type(exc).__name__}: {exc}"}
            finally:
                if registry is not None:
                    registry.close()
            from ..operations.registry import record_registry_status
            try:
                record_registry_status(cfg, source_run_id=run_id, fact_commit_id=diagnostics["commit_id"],
                    business_date=run_date, result=diagnostics["translation_registry"])
            except Exception as exc:
                diagnostics["translation_registry"] = {"status": "FAILED", "error": f"REGISTRY_STATUS_PERSIST_FAILED:{exc}", "retryable": True}
        try:
            diagnostics["export_sync"] = acknowledge_compatibility_exports(cfg, diagnostics["commit_id"])
            if diagnostics["export_sync"].get("status") != "SUCCESS":
                log.warning("SQLite PRIMARY 已提交，但兼容导出仍待同步: %s", diagnostics["export_sync"])
                return "DB_COMMITTED_EXPORT_PENDING"
        except Exception as e:
            diagnostics.update({"export_sync": {"status": "PENDING", "error": f"{type(e).__name__}: {e}"}})
            log.error("SQLite PRIMARY 兼容导出确认失败: %s", e)
            return "DB_COMMITTED_EXPORT_PENDING"
    log.info("正式提交完成: Master + known_skus + offline_skus（FULL_COMMIT）")
    return "FULL_COMMIT"


def _print_report(rep: dict, qa) -> None:
    lines = [
        f"Action Daily Monitor {rep['run_date']}",
        f"昨日 CURRENT: {rep['yesterday_current']}",
        f"今日官网 SKU: {rep['today_sku']}",
        f"ACTIVE: {rep['today_sku'] - rep['new'] - rep['reappeared']}",
        f"NEW: {rep['new']}",
        f"REAPPEARED: {rep['reappeared']}",
        f"MISSING_FIRST: {rep['missing_first']}",
        f"MISSING_CONTINUED: {rep['missing_continued']}",
        f"OFFLINE: {rep['offline']}",
        f"价格下降: {rep['price_down']}",
        f"价格上涨: {rep['price_up']}",
        f"开始促销: {rep['promo_start']}",
        f"结束促销: {rep['promo_end']}",
        f"官网 Nuevo 开启: {rep['new_badge_on']}",
        f"官网 Nuevo 结束: {rep['new_badge_off']}",
        f"内容变化: {rep['content_change']}",
        f"异常: {rep['anomalies']}",
        f"QA: {rep['qa_state']}",
        f"提交状态: {rep.get('commit_status', '-')}",
        f"Master: {rep['master']}",
        f"Snapshot: {rep['snapshot']}",
    ]
    print("=" * 56)
    print("\n".join(lines))
    print("=" * 56)
    for k, (ok, msg) in qa.checks.items():
        print(f"  QA[{k}]: {'OK ' if ok else 'X  '} {msg}")
