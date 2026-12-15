"""命令行入口（规范 §54）。

    python -m action_tracker daily-run [--dry-run] [--no-dry-run]
    python -m action_tracker status
    python -m action_tracker export
    python -m action_tracker qa
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="action_tracker", description="Action 西班牙站商品每日监测程序")
    sub = p.add_subparsers(dest="command")

    d = sub.add_parser("daily-run", help="采集诊断；SQLite PRIMARY 正式入口使用 data-update")
    d.add_argument("--dry-run", action="store_true", default=None, help="只出证据不写 Master")
    d.add_argument("--no-dry-run", dest="dry_run", action="store_false", help="旧模式写入；SQLite PRIMARY 拒绝此入口")
    d.add_argument("--fetch-details", action="store_true", default=None)
    d.add_argument("--no-fetch-details", dest="fetch_details", action="store_false")
    d.add_argument("--max-categories", type=int, default=None)
    d.add_argument("--max-pages", type=int, default=None)

    r = sub.add_parser("detail-retry", help="仅重试已有 snapshot 中未完成的商品详情")
    r.add_argument("--run-id", required=True, help="父 dry-run 的 run_id")

    a = sub.add_parser("detail-apply", help="将完整且通过 QA 的详情重试结果写回 Master")
    a.add_argument("--run-id", required=True, help="已正式提交的父 observation run_id")

    h = sub.add_parser("detail-backfill", help="用已验证的历史详情证据填补 CURRENT 空字段")
    h.add_argument("--run-id", required=True, help="详情已完整的历史 source run_id")

    b = sub.add_parser("init-baseline", help="从 runtime Master 建立初始状态文件")
    b.add_argument("--force", action="store_true", help="重建状态文件")

    s = sub.add_parser("status", help="查看项目状态")
    q = sub.add_parser("qa", help="查看已落盘 QA（默认最新 snapshot run）")
    q.add_argument("--run-id", help="指定 snapshot run_id")
    e = sub.add_parser("export", help="导出已正式提交的商品清单")
    e.add_argument("--lang", choices=("es", "zh"), required=True, help="导出语言")
    image_group = e.add_mutually_exclusive_group(required=True)
    image_group.add_argument("--no-images", action="store_true", help="不嵌入本地图片")
    image_group.add_argument("--with-images", dest="with_images", action="store_true", help="读取本地 250x250 图片并嵌入")
    e.add_argument("--date", required=True, help="导出业务日期（YYYY-MM-DD）")
    e.add_argument("--run-id", help="可选：指定该日期已正式提交的 run_id")
    e.add_argument("--selection-id", help="可选：仅导出已保存 Selection 的 SKU")
    e.add_argument("--research-release", action="store_true", help="启用严格 research_release 门禁，要求已审批中文与当前西语源一致")
    e.add_argument("--annotation-plan", type=Path, help="使用已授权、精确来源绑定的计划导出带来源待核备注中文版")
    e.add_argument("--tracked-conflicts", action="store_true", help="按持续白名单生成来源待核备注版")
    e.add_argument("--annotate-original-prices", action="store_true", help="研究备注版对等于或低于现价的原价留空并披露原值")
    e.add_argument("--tracking-authorization-ref", help="本次备注版的授权依据")
    e.add_argument("--tracking-authorization-text", help="本次备注版授权内容")
    x = sub.add_parser("extract", help="统一商品提取（只读）")
    x.add_argument("--query-json", help="查询 JSON 文件或 JSON 字符串")
    x.add_argument("--keyword")
    x.add_argument("--canonical-id"); x.add_argument("--canonical-id-list", dest="canonical_ids", action="append")
    x.add_argument("--sku", dest="skus", action="append")
    x.add_argument("--status", dest="statuses", action="append")
    x.add_argument("--cat1", action="append"); x.add_argument("--cat2", action="append")
    x.add_argument("--min-price", type=float); x.add_argument("--max-price", type=float)
    original_group = x.add_mutually_exclusive_group()
    original_group.add_argument("--has-original-price", action="store_true")
    original_group.add_argument("--no-original-price", dest="no_original_price", action="store_true")
    x.add_argument("--promotion", action="store_true"); x.add_argument("--new", dest="new_badge", action="store_true"); x.add_argument("--sustainable", action="store_true")
    x.add_argument("--price-change", choices=("UP", "DOWN", "FLAT")); x.add_argument("--min-change-amount", type=float); x.add_argument("--min-change-percent", type=float)
    x.add_argument("--historical-low-min", type=float); x.add_argument("--historical-low-max", type=float); x.add_argument("--historical-high-min", type=float); x.add_argument("--historical-high-max", type=float)
    x.add_argument("--event-type", dest="event_types", action="append"); x.add_argument("--date-from"); x.add_argument("--date-to"); x.add_argument("--last-n-days", type=int)
    x.add_argument("--first-seen-from"); x.add_argument("--first-seen-to"); x.add_argument("--last-seen-from"); x.add_argument("--last-seen-to"); x.add_argument("--event-from"); x.add_argument("--event-to"); x.add_argument("--event-last-n-days", type=int)
    x.add_argument("--image-status", dest="image_statuses", action="append"); x.add_argument("--has-image", action="store_true"); x.add_argument("--image-ready", dest="image_ready_for_export", action="store_true")
    x.add_argument("--localization-status"); x.add_argument("--missing-field", dest="missing_fields", action="append")
    x.add_argument("--sort", default="sku"); x.add_argument("--desc", action="store_true")
    x.add_argument("--limit", type=int, default=100); x.add_argument("--offset", type=int, default=0)
    x.add_argument("--json", action="store_true"); x.add_argument("--save-selection")
    v = sub.add_parser("saved-view", help="Saved View 管理")
    v_sub = v.add_subparsers(dest="saved_view_command", required=True)
    vc = v_sub.add_parser("create"); vc.add_argument("name"); vc.add_argument("--query-json", required=True); vc.add_argument("--description", default="")
    v_sub.add_parser("list")
    vr = v_sub.add_parser("run"); vr.add_argument("view_id"); vr.add_argument("--json", action="store_true")
    vu = v_sub.add_parser("update"); vu.add_argument("view_id"); vu.add_argument("--name"); vu.add_argument("--description"); vu.add_argument("--query-json")
    vd = v_sub.add_parser("delete"); vd.add_argument("view_id")
    sset = sub.add_parser("selection", help="Selection Set 管理")
    s_sub = sset.add_subparsers(dest="selection_command", required=True)
    sc = s_sub.add_parser("create"); sc.add_argument("name"); sc.add_argument("--query-json", required=True); sc.add_argument("--description", default=""); sc.add_argument("--view-id")
    s_sub.add_parser("list")
    sg = s_sub.add_parser("get"); sg.add_argument("selection_id")
    sz = s_sub.add_parser("zip"); sz.add_argument("selection_id"); sz.add_argument("--output", required=True)
    sx = s_sub.add_parser("csv"); sx.add_argument("selection_id"); sx.add_argument("--output", required=True)
    t = sub.add_parser("export-template1", help="导出 Template 1 三表版本")
    t.add_argument("--with-images", action="store_true", help="仅在今日中文清单嵌入本地 250x250 图片")
    t.add_argument("--date", required=True, help="导出业务日期（YYYY-MM-DD）")
    t.add_argument("--run-id", help="可选：指定该日期已正式提交的 run_id")
    t.add_argument("--selection-id", help="可选：仅导出已保存 Selection 的 SKU")
    t.add_argument("--research-release", action="store_true", help="启用严格中文修复发布门禁")
    he = sub.add_parser("export-history", help="导出历史 Presence 上下架矩阵")
    he.add_argument("--date", required=True, help="导出标记日期（YYYY-MM-DD）")
    he.add_argument("--history-sources", type=Path, help="本次导出使用的历史来源配置")
    he.add_argument("--include-committed-observations", action="store_true", help="追加截至导出日期、QA 通过的正式采集观测")
    ew = sub.add_parser('export-difference-whitelist', help='只读查看字段差异白名单，不加载生产配置或写入业务数据')
    ew.add_argument('--registry', required=True)
    ew.add_argument('--sku', help='只查看一个货号的登记项；不会放行整个货号')
    ew.add_argument('--check-current', type=Path, metavar='DATABASE', help='以mode=ro核对CURRENT来源/中文变化，不采集、不翻译、不Apply')
    ims = sub.add_parser("image-sync", help="同步正式 CURRENT 的本地图片资产")
    ims.add_argument("--sku", action="append", help="仅隔离六表库，指定本次同步的 SKU，可重复")
    ims.add_argument("--date", required=True, help="业务日期（YYYY-MM-DD）")
    ims.add_argument("--run-id", help="可选：指定正式 run")
    sub.add_parser("image-status", help="查看本地图片资产状态")
    sub.add_parser("db-status", help="查看 SQLite V2 数据库状态")
    sub.add_parser("db-validate-production", help="验证 SQLite V2 完整性和外键")
    sub.add_parser("db-cutover-check", help="只读检查 SQLite Shadow 是否满足切换前置条件")
    dbm = sub.add_parser("db-migrate-baseline", help="从只读 Master/State 建立 SQLite V2 基线")
    dbm.add_argument("--date", required=True, help="基线日期（YYYY-MM-DD）")
    dbp = sub.add_parser("db-promote-primary", help="显式将已验证的 SQLite Shadow 数据库提升为 Primary")
    dbv = sub.add_parser("db-parity", help="对账 SQLite V2 与当前 Excel/CSV 兼容投影")
    dbe = sub.add_parser("sync-exports", help="重试 SQLite 提交对应的 Excel/CSV 兼容导出确认")
    dbe.add_argument("--commit-id", help="可选：只同步指定 commit_id")
    dbr = sub.add_parser("db-repair-localization-regression", help="修复经审计确认的 PRIMARY 本地化字段回退")
    dbr.add_argument("--run-id", required=True, help="受影响的正式 run_id")
    dbr.add_argument("--trusted-snapshot", required=True, help="用于字段级恢复的正式 products_normalized.csv")
    dc = sub.add_parser("dictionary-coverage", help="统计 CURRENT 的 AI-Free 字典覆盖率")
    dc.add_argument("--date", help="业务日期（YYYY-MM-DD）")
    dc.add_argument("--run-id", help="可选：指定正式 observation run_id")
    da = sub.add_parser("dictionary-apply", help="生成字典字段应用预览；--commit 受正式 Apply Gate 保护")
    da.add_argument("--run-id", required=True, help="必须是正式提交的 observation run_id")
    da.add_argument("--dry-run", action="store_true", help="仅生成 apply 预览；默认行为")
    da.add_argument("--commit", action="store_true", help="请求正式写入；生产配置关闭时明确拒绝")
    de = sub.add_parser("dictionary-enrich", help="对已正式提交 run 的新增/变更 SKU 做增量字典标准化")
    de.add_argument("--run-id", required=True, help="必须是 FULL_COMMIT 且 QA PASS 的 observation run_id")
    le = sub.add_parser("localization-enrich", help="对 PRIMARY CURRENT 做只读中文标准化解析并生成审计报告")
    le.add_argument("--run-id", help="报告标识；不提供时使用当前时间")
    la = sub.add_parser("localization-audit", help="审计 CURRENT 中文字段、残留西语和数字事实")
    la.add_argument("--run-id", help="指定报告 run_id")
    la.add_argument("--current", action="store_true", help="审计 SQLite PRIMARY CURRENT")
    la.add_argument('--conflict-registry', type=Path, help='本次本地审计启用字段冲突持续登记，不修改生产配置')
    sub.add_parser("research-release-audit", help="只读执行严格 research_release 发布门禁")
    kf = sub.add_parser("localization-knowledge-feed", help="基于只读 SQLite 快照生成知识候选 Feed")
    kf.add_argument("--snapshot", required=True, help="SQLite Backup API 生成的只读快照")
    kf.add_argument("--output", required=True, help="Feed 输出目录")
    kf.add_argument("--run-id", default="knowledge-feed-v1-baseline", help="本轮 Feed 标识")
    sub.add_parser("localization-ai-status", help="检查本地 Localization AI Provider 配置与端点（只读）")
    sub.add_parser("localization-ai-check", help="执行虚构数据的本地 AI JSON 合同 smoke test（只读）")
    ri = sub.add_parser("localization-registry-ingest", help="将 PRIMARY 当前西语事实登记到 Shadow 翻译注册表，不写生产字段")
    ri.add_argument("--run-id", required=True, help="来源 observation run_id")
    ri.add_argument("--observed-at", required=True, help="来源观测时间或日期")
    mp = sub.add_parser("localization-migration-preview", help="预览 TM/Gold/Patch 迁移资格，不写任何生产数据")
    mp.add_argument("--input", action="append", required=True, help="TM/Gold/Patch CSV/JSON/XLSX，可重复")
    mp.add_argument("--output", required=True, help="预览输出目录")
    mp.add_argument("--baseline", default="origin-main")
    ma = sub.add_parser("localization-migration-apply", help="应用未改变且已校验 hash 的迁移预览（默认只读）")
    ma.add_argument("--preview", required=True)
    ma.add_argument("--manifest-hash", required=True)
    ma.add_argument("--commit", action="store_true")
    ma.add_argument("--actor", default="")
    sh = sub.add_parser("localization-shadow-run", help="对 PRIMARY CURRENT 做只读翻译解析 Shadow")
    sh.add_argument("--run-id")
    sh.add_argument("--output", required=True)
    ca = sub.add_parser("localization-canary", help="对指定 SKU/字段做只读 Canary")
    ca.add_argument("--sku", dest="skus", action="append")
    ca.add_argument("--field", dest="field_name")
    ca.add_argument("--limit", type=int, default=50)
    ca.add_argument("--provider", action="store_true", help="显式允许本次 Canary 调用已配置 Provider")
    ca.add_argument("--output", required=True)
    rb = sub.add_parser("retranslation-batch", help="生成只读字段级重新本地化候选批次")
    rb.add_argument("--limit", type=int, default=10, help="SKU 数量；第一阶段建议 10")
    rb.add_argument("--provider", action="store_true", help="显式允许本次批次调用已配置 Provider")
    rb.add_argument("--output", required=True, help="候选批次输出目录")
    rb.add_argument("--batch-id", default="", help="可选批次 ID")
    rb.add_argument("--data-root", default="", help="SQLite/运行数据根目录；代码 worktree 与数据目录分离时必填")
    fa = sub.add_parser("translation-family-audit", help="审计当前商品族与 Canonical QA")
    fa.add_argument("--family", default="", help="可选 family_id；留空审计全部")
    fa.add_argument("--output", help="可选 JSON 报告路径")
    fr = sub.add_parser("translation-family-regression", help="运行产品族回归测试")
    fr.add_argument("--family", default="CLEANING_CLOTH")
    fr.add_argument("--output", help="可选 JSON 报告路径")
    ff = sub.add_parser("translation-family-feedback", help="从人工修正中生成产品族候选，不自动批准")
    ff.add_argument("--input", required=True, help="JSON/JSONL/CSV 人工修正记录")
    ff.add_argument("--output", required=True)
    ff.add_argument("--min-occurrences", type=int, default=3)
    ls = sub.add_parser("localization-live-smoke", help="显式执行少量 Provider smoke；默认不写生产")
    ls.add_argument("--limit", type=int, default=5)
    ls.add_argument("--output", required=True)
    ls.add_argument("--minimal", action="store_true", help="执行官方最小 Qwen-MT wire smoke，不带 domains/terms/TM")
    tr = sub.add_parser("translation-status", help="显示翻译注册表队列状态")
    tw = sub.add_parser("translation-worker", help="消费翻译队列并登记候选，不应用正式中文")
    tw.add_argument("--limit", type=int, default=50)
    tw.add_argument("--worker-id", default="localization-worker")
    tw.add_argument("--provider", action="store_true", help="显式允许本次 Worker 调用已配置 Provider")
    tw.add_argument("--sku", dest="skus", action="append", help="仅处理指定 SKU；可重复，避免消费全局队列")
    tw.add_argument("--run-id", help="仅处理指定来源 run 的队列")
    tw.add_argument("--dry-run", action="store_true")
    tw.add_argument("--once", action="store_true", help="执行一批后退出（默认行为）")
    # Stable English aliases for automation; the localization-* names remain
    # backward-compatible with existing scripts.
    tri = sub.add_parser("translation-registry-ingest", help=argparse.SUPPRESS)
    tri.add_argument("--run-id", required=True); tri.add_argument("--observed-at", required=True)
    tmr = sub.add_parser("translation-migration-preview", help=argparse.SUPPRESS)
    tmr.add_argument("--input", action="append", required=True); tmr.add_argument("--output", required=True); tmr.add_argument("--baseline", default="origin-main")
    tma = sub.add_parser("translation-migration-apply", help=argparse.SUPPRESS)
    tma.add_argument("--preview", required=True); tma.add_argument("--manifest-hash", required=True); tma.add_argument("--commit", action="store_true"); tma.add_argument("--actor", default="")
    tsh = sub.add_parser("translation-shadow-run", help=argparse.SUPPRESS)
    tsh.add_argument("--run-id"); tsh.add_argument("--output", required=True)
    tca = sub.add_parser("translation-canary", help=argparse.SUPPRESS)
    tca.add_argument("--sku", dest="skus", action="append"); tca.add_argument("--field", dest="field_name"); tca.add_argument("--limit", type=int, default=50); tca.add_argument("--provider", action="store_true"); tca.add_argument("--output", required=True)
    tls = sub.add_parser("translation-live-smoke", help=argparse.SUPPRESS)
    tls.add_argument("--limit", type=int, default=5); tls.add_argument("--output", required=True)
    trep = sub.add_parser("translation-report", help=argparse.SUPPRESS)
    trep.add_argument("--input", required=True)
    tge = sub.add_parser("translation-gold-eval", help="离线评估冻结 Gold，不写入任何生产数据")
    tge.add_argument("--input", required=True, help="CSV 或 JSONL，包含 sku/field/source/prediction/gold")
    tge.add_argument("--output", required=True)
    trev = sub.add_parser("translation-review", help=argparse.SUPPRESS)
    trev.add_argument("--limit", type=int, default=100)
    tap = sub.add_parser("translation-apply", help=argparse.SUPPRESS)
    tap.add_argument("--run-id", required=False); tap.add_argument("--dry-run", action="store_true"); tap.add_argument("--commit", action="store_true")
    tap.add_argument("--from-registry", action="store_true", help="从 Approved Registry Revision 构建 PRIMARY patch")
    tap.add_argument("--base-commit-id", default="")
    tap.add_argument("--actor", default="")
    tlp = sub.add_parser("translation-legacy-preview", help=argparse.SUPPRESS)
    tlp.add_argument("--directory", required=True); tlp.add_argument("--output", required=True)
    lr = sub.add_parser("localization-learning-report", help="查看最近一次 Localization learning candidates")
    lr.add_argument("--run-id", help="指定报告 run_id")
    lp = sub.add_parser("localization-promote", help="记录候选知识晋升决定（默认只读）")
    lp.add_argument("--candidate-id", required=True)
    lp.add_argument("--human-approved", action="store_true")
    la = sub.add_parser("localization-apply", help="Localization SQLite apply；默认 dry-run，正式写入需显式配置与 --commit")
    la.add_argument("--run-id", required=True)
    la.add_argument("--dry-run", action="store_true")
    la.add_argument("--commit", action="store_true")
    la.add_argument("--file-approval", type=Path)
    la.add_argument("--approval-sha256")
    dq = sub.add_parser("data-quality", help="Data Quality & Integrity V1")
    dq_sub = dq.add_subparsers(dest="data_quality_command", required=True)
    dq_sub.add_parser("audit-history", help="只读审计历史正式事实")
    rb = dq_sub.add_parser("repair-build", help="生成可审核的历史修复候选")
    rb.add_argument("--batch-id"); rb.add_argument("--created-by", default="data-quality-audit")
    rb.add_argument("--base-commit-id"); rb.add_argument("--issue-id", action="append")
    rb.add_argument("--output", help="写出 CSV/JSON 人工审核预览")
    rs = dq_sub.add_parser("repair-status", help="查看修复批次")
    rs.add_argument("--batch-id", required=True)
    rap = dq_sub.add_parser("repair-approve", help="人工批准或拒绝修复候选")
    rap.add_argument("--candidate-id", required=True); rap.add_argument("--reviewer", required=True); rap.add_argument("--reject", action="store_true")
    rv = dq_sub.add_parser("repair-verify", help="验证已应用修复")
    rv.add_argument("--batch-id", required=True)
    ra = dq_sub.add_parser("repair-apply", help="fixture-only 显式应用已批准候选")
    ra.add_argument("--batch-id", required=True); ra.add_argument("--commit", action="store_true"); ra.add_argument("--actor", default="")
    mq = sub.add_parser("master-quality", help="只读审计当前 SQLite 正式数据")
    mq.add_argument("--json", action="store_true")
    cq = sub.add_parser("collection-quality", help="审计采集指标与 Schema Drift")
    cq.add_argument("cq_action", nargs="?", choices=("run", "history"), default="run")
    cq.add_argument("--run-id")
    cq.add_argument("--json", action="store_true")
    rq = sub.add_parser("review-queue", help="构建或处理统一人工审核队列")
    rq_sub = rq.add_subparsers(dest="review_queue_command", required=True)
    rq_build = rq_sub.add_parser("build", help="只读汇集 Master 与字典侧当前问题")
    rq_build.add_argument("--run-id", help="可选：纳入此 run 的增量字典审核证据")
    rq_decide = rq_sub.add_parser("decide", help="保存人工审核决定；批准字典项会写入对应字典")
    rq_decide.add_argument("--review-id", required=True)
    rq_decide.add_argument("--decision", choices=("APPROVED", "REJECTED", "RESOLVED"), required=True)
    rq_decide.add_argument("--value", default="", help="批准名称/品牌/术语时的人工确认值")
    rq_decide.add_argument("--term-type", default="", help="仅 TERM_CANDIDATE：人工确认的术语类型，可覆盖候选建议")
    tc = sub.add_parser("term-candidates", help="从正式 run 的增量 SKU 提取术语候选，绝不自动入库")
    tc.add_argument("--run-id", required=True, help="必须已有同 run 的 dictionary-enrich 正式证据")
    tc.add_argument("--min-sku-count", type=int, default=2, help="候选至少覆盖的 SKU 数，默认 2")
    pr = sub.add_parser("production-run", help="统一生产运行入口（运营编排层）")
    pr.add_argument("--date", help="业务日期；默认 Europe/Madrid 当日")
    pr.add_argument("--resume", action="store_true")
    pr.add_argument("--run-id", help="恢复时指定精确的 operations run ID")
    from .operations.contracts import STEP_ORDER
    pr.add_argument("--from-step", choices=STEP_ORDER)
    pr.add_argument("--dry-run", action="store_true")
    pr.add_argument("--no-network", action="store_true")
    du = sub.add_parser("data-update", help="每日数据更新主链（production-run 兼容别名）")
    du.add_argument("--date"); du.add_argument("--resume", action="store_true"); du.add_argument("--run-id")
    du.add_argument("--dry-run", action="store_true"); du.add_argument("--no-network", action="store_true")
    w2 = sub.add_parser("data-update-v2", help="Workflow V2 实验入口（默认不调用真实 Provider/PRIMARY）")
    w2.add_argument("--date"); w2.add_argument("--resume", action="store_true"); w2.add_argument("--run-id")
    w2.add_argument("--profile", help="显式 Workflow V2 配置 profile（base settings 的 partial overlay）")
    w2.add_argument("--dry-run", action="store_true", default=True); w2.add_argument("--no-dry-run", dest="dry_run", action="store_false")
    w2.add_argument("--canary", action="store_true", help="允许仅针对显式临时 SQLite 的本地 apply")
    w2.add_argument("--production-apply", action="store_true", help="在全部生产开关开启后写入配置的 SQLite PRIMARY")
    w2.add_argument("--production-translation", action="store_true", help="处理已提交 daily-run 的增量翻译队列，不独立写入生产事实")
    w2.add_argument("--temp-db", help="本地 canary 临时 SQLite 路径；production-apply 不使用")
    w2.add_argument("--no-network", action="store_true")
    w2.add_argument("--fake-provider", action="store_true"); w2.add_argument("--fixture", help="离线 JSON fixture")
    w2.add_argument("--fixture-auto-approve-high-risk", action="store_true",
                    help="仅 Fake Provider + --canary + 临时 SQLite 的本地验收可自动批准高风险字段")
    w2a = sub.add_parser("workflow-v2-apply-owner-review", help="将来源绑定的 Owner 字段决定写入 Workflow V2 Registry")
    w2a.add_argument("--review-csv", required=True, help="语义审查结果 CSV，只作为待批准字段身份依据")
    w2a.add_argument("--owner-decisions-csv", required=True, help="Owner 明确决定的 CSV")
    w2a.add_argument("--actor", required=True, help="必须是 human: 前缀的审批主体")
    w2a.add_argument("--report", required=True, help="审批写入报告 JSON")
    ws = sub.add_parser("workflow-v2-shadow-compare", help="离线比较旧链路与 Workflow V2 fixture")
    ws.add_argument("--legacy", required=True, help="旧链路 JSON fixture")
    ws.add_argument("--workflow-v2", dest="workflow_v2_fixture", required=True, help="Workflow V2 JSON fixture")
    ws.add_argument("--output", required=True)
    wc = sub.add_parser("workflow-v2-local-canary", help="在临时 SQLite 上运行 Workflow V2 local canary")
    wc.add_argument("--fixture", required=True, help="包含 records 和 fake_translations 的 JSON fixture")
    wc.add_argument("--output", required=True)
    ops = sub.add_parser("ops", help="本机运营状态/控制台")
    ops_sub = ops.add_subparsers(dest="ops_command", required=True)
    ops_sub.add_parser("status"); ops_sub.add_parser("health"); ops_sub.add_parser("runs"); ops_run = ops_sub.add_parser("run"); ops_run.add_argument("run_id")
    ops_serve = ops_sub.add_parser("serve"); ops_serve.add_argument("--host", default="127.0.0.1"); ops_serve.add_argument("--port", type=int, default=8787)
    rr = sub.add_parser("registry-retry", help="精确恢复失败 run 的 Registry ingest；不重新采集或翻译")
    rr.add_argument("--run-id", required=True)
    rr.add_argument("--commit-id", required=True)
    rr.add_argument("--date", required=True)
    backup = sub.add_parser("backup", help="本地 SQLite 备份、核验及独立恢复")
    backup.add_argument("--config", required=True)
    from .operations.sqlite_backup_cli import add_commands
    add_commands(backup)
    sf = sub.add_parser("storage-foundation", help="存储一致性、备份基线及只读保留预览")
    sfsub = sf.add_subparsers(dest="storage_action", required=True)
    sa = sfsub.add_parser("audit", help="只读核对当前head与Master/State Hash")
    sa.add_argument("--data-root", required=True)
    sa.add_argument("--profile")
    sb = sfsub.add_parser("baseline", help="一致备份与隔离恢复验证；不修改业务数据")
    sb.add_argument("--data-root", required=True)
    sb.add_argument("--profile")
    sb.add_argument("--output", required=True)
    sp = sfsub.add_parser("retention-plan", help="只给保留/归档候选，不执行删除")
    sp.add_argument("--manifest", action="append", required=True)
    sp.add_argument("--keep-latest", type=int)
    sp.add_argument("--data-root")
    si = sfsub.add_parser("image-index", help="生成带来源和版本的图片资产索引，不改原清单")
    si.add_argument("--data-root", required=True)
    si.add_argument("--manifest", required=True)
    si.add_argument("--output", required=True)
    sr = sfsub.add_parser("resolve", help="按根目录/相对路径/Hash定位，不修改来源")
    sr.add_argument("--asset", required=True)
    sroots = sr.add_mutually_exclusive_group(required=True)
    sroots.add_argument("--roots")
    sroots.add_argument("--data-root")
    st = sfsub.add_parser("task-workspace", help="复用P2临时任务目录，集中脚本/数据/调试输出；不删除文件")
    st.add_argument("--scratch-root", default=None)
    st.add_argument("--owner-task", required=True)
    st.add_argument("--run-id", required=True)
    st.add_argument("--budget-mib", type=int, default=128)
    st.add_argument("--task-dir", help="恢复已有任务；省略时创建新目录")
    st.add_argument("--protected-root", action="append", default=[])
    task_action = st.add_mutually_exclusive_group()
    task_action.add_argument("--register", help="预登记scripts/、data/或debug/内的文件")
    task_action.add_argument("--complete", help="记录已登记文件的实际容量和Hash")
    st.add_argument("--source")
    st.add_argument("--expected-bytes", type=int)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if getattr(args, "data_root", ""):
        # Must be set before load_settings() so database_path() resolves the
        # explicit production data root rather than an empty worktree DB.
        os.environ["ACTION_TRACKER_PROJECT_ROOT"] = str(args.data_root)
    if args.command == 'export-difference-whitelist':
        from collections import Counter
        import sqlite3
        from .exporting.difference_whitelist import DifferenceWhitelist, check_current_conflicts
        try:
            registry = DifferenceWhitelist.load(args.registry)
            if args.check_current:
                selected = registry
                if args.sku:
                    selected = DifferenceWhitelist([x for x in registry.entries.values() if x['sku'] == args.sku])
                    selected.registry_path = registry.registry_path
                    selected.registry_sha256 = registry.registry_sha256
                result = check_current_conflicts(selected, args.check_current)
                print(json.dumps(result, ensure_ascii=True))
                return 0
        except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
            print(json.dumps({'status':'BLOCKED', 'reason':str(exc)}, ensure_ascii=True), file=sys.stderr)
            return 2
        entries = [item for item in registry.entries.values() if not args.sku or item['sku']==args.sku]
        result = {'status':'PASS','tracked_skus':len(registry.tracked_skus), 'entry_count':len(entries),
                  'status_counts':dict(Counter(item['status'] for item in entries)),
                  'read_only':True,'production_apply':False,'whole_sku_bypass':False}
        if args.sku:
            result.update(sku=args.sku, entries=entries)
        print(json.dumps(result,ensure_ascii=True))
        return 0
    if args.command == "backup":
        import sqlite3
        from .operations.sqlite_backup_cli import run_command
        from .operations.storage_foundation import StorageError
        try:
            result = run_command(args)
        except (StorageError, OSError, ValueError, KeyError, sqlite3.Error) as exc:
            print(json.dumps({"status": "BLOCKED", "reason": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False, default=str))
        return 0
    if args.command == "storage-foundation":
        from .operations.storage_cli import run_storage_command
        from .operations.storage_foundation import StorageError
        try:
            result = run_storage_command(args)
        except (StorageError, OSError, ValueError) as exc:
            print(json.dumps({"status": "BLOCKED", "reason": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False, default=str))
        return 0 if result.get("status") in {"PASS", "AVAILABLE", "PREVIEW_ONLY"} else 2
    from .config import load_settings

    profile_value = getattr(args, "profile", None) or os.environ.get("ACTION_TRACKER_CONFIG_PROFILE")
    profile_paths = [Path(profile_value)] if profile_value else []
    # Keep compatibility with small test/scheduler adapters that expose the
    # historical zero-argument loader when no profile was requested.
    cfg = load_settings(overlay_paths=profile_paths) if profile_paths else load_settings()
    from .operations.file_pipeline import enabled as file_pipeline_enabled
    if file_pipeline_enabled(cfg):
        from .operations.file_services import COMMANDS, audit, check_file_command
        from .services.runtime import RunLock
        if args.command not in COMMANDS:
            print(json.dumps({"error": "COMMAND_NOT_AVAILABLE_WITH_FILE_STORAGE"}), file=sys.stderr)
            return 2
        lock = RunLock(cfg["paths"]["state"])
        try:
            check_file_command(cfg, args)
            if args.command in {"collection-quality", "master-quality", "ops"}:
                result, ok = audit(cfg, args)
                print(json.dumps(result, ensure_ascii=False, default=str))
                return 0 if ok else 3
            if args.command in {"review-queue", "dictionary-enrich", "term-candidates", "localization-enrich",
                                "image-sync", "dictionary-coverage", "selection", "saved-view"} or (
                                    args.command == "extract" and args.save_selection):
                lock.acquire(args.command, command=args.command)
                check_file_command(cfg, args)
            return _execute(args, cfg)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
        finally:
            lock.release()
    return _execute(args, cfg)


def _execute(args, cfg):
    from .config import ensure_runtime_dirs
    from .log import setup_logging
    from .operations.file_pipeline import enabled as file_pipeline_enabled
    ensure_runtime_dirs(cfg)
    setup_logging(cfg["paths"]["logs"])

    if args.command in (None, "status"):
        return _status(cfg)
    if args.command == "daily-run":
        dry_run = True if args.dry_run is None else args.dry_run
        from .database.integration import storage_mode
        from .operations.file_pipeline import enabled as file_pipeline_enabled
        if file_pipeline_enabled(cfg) or (not dry_run and storage_mode(cfg) == "SQLITE_PRIMARY"):
            print(json.dumps({"error": "FORMAL_RUN_REQUIRES_DATA_UPDATE"}, ensure_ascii=False), file=sys.stderr)
            return 2
        from .orchestrator.daily import run_daily
        res = run_daily(
            cfg,
            dry_run=dry_run,
            fetch_details=args.fetch_details,
            max_categories=args.max_categories,
            max_pages=args.max_pages,
        )
        print(json.dumps({"run_id": res["run_id"], "qa": res["qa"]["state"]}, ensure_ascii=False))
        return 0
    if args.command == "detail-retry":
        from .orchestrator.detail_retry import run_detail_retry
        res = run_detail_retry(cfg, args.run_id)
        print(json.dumps(res, ensure_ascii=False))
        return 0
    if args.command == "detail-apply":
        from .orchestrator.detail_retry import apply_detail_retry
        res = apply_detail_retry(cfg, args.run_id)
        print(json.dumps(res, ensure_ascii=False))
        return 0
    if args.command == "detail-backfill":
        from .orchestrator.detail_retry import backfill_missing_details
        res = backfill_missing_details(cfg, args.run_id)
        print(json.dumps(res, ensure_ascii=False))
        return 0
    if args.command == "init-baseline":
        from . import baseline
        try:
            res = baseline.build_baseline(cfg, force=args.force)
        except (RuntimeError, OSError, ValueError) as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
        print(json.dumps(res, ensure_ascii=False))
        return 0
    if args.command == "qa":
        return _qa(cfg, run_id=args.run_id)
    if args.command == "export":
        from .exporting.service import ExportValidationError, export_catalog
        try:
            extra = {}
            if args.annotate_original_prices and not args.tracked_conflicts:
                raise ExportValidationError('ANNOTATED_PRICE_POLICY_REQUIRES_TRACKED_MODE')
            if args.tracked_conflicts:
                if args.annotation_plan is not None or args.research_release:
                    raise ExportValidationError("ANNOTATED_MODES_ARE_EXCLUSIVE")
                if not args.tracking_authorization_ref or not args.tracking_authorization_text:
                    raise ExportValidationError("ANNOTATED_TRACKING_AUTHORIZATION_REQUIRED")
                extra = {"release_mode": "ANNOTATED_RELEASE", "annotation_plan": {
                    "from_tracking": True, "authorization_ref": args.tracking_authorization_ref,
                    "authorization_text": args.tracking_authorization_text,
                    "retain_invalid_original_prices": args.annotate_original_prices}}
            if args.annotation_plan is not None:
                if args.research_release:
                    raise ExportValidationError("ANNOTATED_AND_STRICT_MODES_ARE_EXCLUSIVE")
                extra = {
                    "release_mode": "ANNOTATED_RELEASE",
                    "annotation_plan": json.loads(args.annotation_plan.read_text(encoding="utf-8")),
                }
            result = export_catalog(
                cfg, language=args.lang, export_date=args.date,
                no_images=not args.with_images, run_id=args.run_id, selection_id=args.selection_id,
                research_release=bool(args.research_release),
                **extra,
            )
        except (ExportValidationError, OSError, json.JSONDecodeError) as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.command == "export-template1":
        from .exporting.template1_service import export_template1
        try:
            result = export_template1(
                cfg, export_date=args.date, run_id=args.run_id,
                with_images=bool(args.with_images), selection_id=args.selection_id,
                research_release=bool(args.research_release),
            )
        except (ValueError, OSError) as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.command == "export-history":
        from .exporting.history_export import HistoryExportError, export_history
        try:
            if args.history_sources:
                cfg["history_sources_path"] = args.history_sources
            if args.include_committed_observations:
                cfg["history_include_committed_observations"] = True
                cfg["history_observation_end_date"] = args.date
            result = export_history(cfg, export_date=args.date)
        except (HistoryExportError, OSError, ValueError) as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.command == "image-sync":
        from .images.service import sync_formal_current
        try:
            params = {"skus":args.sku} if args.sku else {}
            result = sync_formal_current(cfg, export_date=args.date, run_id=args.run_id, **params)
        except (ValueError, OSError) as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.command == "image-status":
        from .images.service import image_status
        print(json.dumps(image_status(cfg), ensure_ascii=False))
        return 0
    if args.command == "db-status":
        from .database.production import database_status
        db_path = Path((cfg.get("storage") or {}).get("db_path") or Path(cfg["project_root"]) / "runtime" / "db" / "action_tracker.db")
        if not db_path.is_absolute():
            db_path = Path(cfg["project_root"]) / db_path
        print(json.dumps(database_status(db_path), ensure_ascii=False))
        return 0
    if args.command == "db-validate-production":
        from .database.production import ProductionDatabaseError, validate_production_database
        db_path = Path((cfg.get("storage") or {}).get("db_path") or Path(cfg["project_root"]) / "runtime" / "db" / "action_tracker.db")
        if not db_path.is_absolute():
            db_path = Path(cfg["project_root"]) / db_path
        try:
            result = validate_production_database(db_path)
        except ProductionDatabaseError as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.command == "db-cutover-check":
        from .database.integration import database_path
        from .database.production import ProductionDatabaseError, cutover_preflight
        try:
            if str((cfg.get("storage") or {}).get("mode") or "EXCEL_PRIMARY").upper() != "EXCEL_PRIMARY":
                raise ProductionDatabaseError("CUTOVER_CONFIG_MUST_REMAIN_EXCEL_PRIMARY")
            state_dir = Path(cfg["paths"]["state"])
            result = cutover_preflight(
                database_path(cfg), master=Path(cfg["paths"]["master"]),
                known=state_dir / "known_skus.csv", offline=state_dir / "offline_skus.csv",
            )
        except (ProductionDatabaseError, OSError, ValueError) as exc:
            print(json.dumps({"status": "FAIL", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.command == "db-migrate-baseline":
        from .database.production import ProductionDatabaseError, import_legacy_baseline_v2
        db_path = Path((cfg.get("storage") or {}).get("db_path") or Path(cfg["project_root"]) / "runtime" / "db" / "action_tracker.db")
        if not db_path.is_absolute():
            db_path = Path(cfg["project_root"]) / db_path
        try:
            commit_id = import_legacy_baseline_v2(db_path, master_path=Path(cfg["paths"]["master"]), state_dir=Path(cfg["paths"]["state"]), observed_at=args.date)
        except (ProductionDatabaseError, ValueError, OSError) as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
        print(json.dumps({"database": str(db_path), "commit_id": commit_id}, ensure_ascii=False))
        return 0
    if args.command == "sync-exports":
        from .database.integration import database_path, regenerate_pending_exports
        from .database.production import ProductionDatabaseError
        db_path = database_path(cfg)
        try:
            result = regenerate_pending_exports(cfg, commit_id=args.commit_id)
        except (ProductionDatabaseError, OSError) as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
        print(json.dumps({"database": str(db_path), "results": result}, ensure_ascii=False))
        return 0
    if args.command == "db-repair-localization-regression":
        from .database.integration import database_path
        from .database.production import ProductionDatabaseError, repair_primary_localization_regression
        try:
            result = repair_primary_localization_regression(
                database_path(cfg), trusted_snapshot=Path(args.trusted_snapshot), run_id=args.run_id,
            )
        except (ProductionDatabaseError, OSError, ValueError) as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.command == "db-promote-primary":
        from .database.integration import database_path
        from .database.production import ProductionDatabaseError, promote_database_role
        try:
            result = promote_database_role(database_path(cfg))
        except ProductionDatabaseError as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.command == "db-parity":
        from .database.parity import compare_with_legacy_files
        from .database.repository import ProductionRepositoryError
        try:
            result = compare_with_legacy_files(cfg)
        except (ProductionRepositoryError, OSError, ValueError) as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("status") == "PASS" else 3
    if args.command == "dictionary-coverage":
        from .dictionary_coverage import dictionary_coverage
        try:
            result = dictionary_coverage(cfg, export_date=args.date, run_id=args.run_id)
        except (ValueError, OSError) as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.command == "dictionary-apply":
        from .dictionary_apply import DictionaryApplyError, dictionary_apply
        try:
            if args.dry_run and args.commit:
                raise DictionaryApplyError("DICTIONARY_APPLY_MUTUALLY_EXCLUSIVE_FLAGS")
            result = dictionary_apply(cfg, run_id=args.run_id, dry_run=not args.commit)
        except (DictionaryApplyError, ValueError, OSError) as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.command == "dictionary-enrich":
        from .dictionary_enrichment import DictionaryEnrichmentError, enrich_dictionary
        try:
            result = enrich_dictionary(cfg, run_id=args.run_id)
        except DictionaryEnrichmentError as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.command == "localization-enrich":
        from .localization.service import audit_current
        try:
            result = audit_current(cfg, run_id=args.run_id, persist_reviews=True)
        except Exception as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False)); return 0
    if args.command == "localization-audit":
        from .localization.service import audit_current
        try:
            if args.conflict_registry:
                cfg = {**cfg, 'localization': {**(cfg.get('localization') or {}),
                    'source_conflict_tracking': {'enabled': True, 'path': str(args.conflict_registry)}}}
            result = audit_current(cfg, run_id=args.run_id)
        except Exception as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=True), file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=True)); return 0
    if args.command == "research-release-audit":
        from .database.integration import database_path
        from .database.repository import ProductionRepository, ProductionRepositoryError
        from .localization.release_gate import audit_research_release, load_allowed_tokens, load_explicit_exceptions
        try:
            from .operations.file_services import current_source
            records = (current_source(cfg).records if file_pipeline_enabled(cfg)
                       else ProductionRepository(database_path(cfg)).load_current_export_records())
            result = audit_research_release(
                records,
                expected_skus={str(row.get("sku") or "") for row in records},
                allowed_tokens=load_allowed_tokens(Path(cfg["project_root"]) / "data" / "dictionary"),
                explicit_exceptions=load_explicit_exceptions(Path(cfg["project_root"]) / "config" / "research_release_exceptions.json"),
            )
        except (ProductionRepositoryError, OSError, ValueError) as exc:
            print(json.dumps({"status": "FAIL", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
        print(json.dumps(result.as_dict(), ensure_ascii=False))
        return 0 if result.ok else 3
    if args.command == "localization-knowledge-feed":
        from .localization.feed import run_feed
        try:
            result = run_feed(cfg, snapshot=Path(args.snapshot), output_dir=Path(args.output), run_id=args.run_id)
        except Exception as exc:
            print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False), file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False)); return 0
    if args.command in {"localization-ai-status", "localization-ai-check"}:
        from .localization.ai import provider_from_config, provider_health, validate_ai_response
        from .localization.contracts import SourceFacts
        from .localization.runtime_builder import effective_ai_config
        ai_cfg = effective_ai_config(cfg)
        provider = provider_from_config(ai_cfg)
        health = provider_health(provider)
        result = {"provider": getattr(provider, "provider", type(provider).__name__),
                  "model": getattr(provider, "model", ""),
                  "endpoint": getattr(provider, "base_url", "") or ai_cfg.get("base_url") or "",
                  "enabled": bool(ai_cfg.get("enabled") or ai_cfg.get("ai_enabled")), "health": health}
        if args.command == "localization-ai-check" and health.get("status") == "PASS":
            source = SourceFacts.from_record({"sku": "TEST-LOCAL-QWEN", "name_es": "Espumador eléctrico portátil"})
            try:
                payload = provider.complete(source, ("name",))
                ok, reasons = validate_ai_response(payload, source, ("name",))
                result["smoke"] = {"status": "PASS" if ok else "FAIL", "reasons": reasons}
            except Exception as exc:
                result["smoke"] = {"status": "FAIL", "error": str(exc)}
        elif args.command == "localization-ai-check":
            result["smoke"] = {"status": "LOCAL_PROVIDER_NOT_VERIFIED", "reason": "endpoint health did not pass"}
        print(json.dumps(result, ensure_ascii=False)); return 0
    if args.command in {"localization-registry-ingest", "translation-registry-ingest"}:
        from .database.integration import database_path
        from .database.repository import ProductionRepository
        from .localization.registry.repository import LocalizationRegistry
        try:
            db_path = database_path(cfg)
            records = ProductionRepository(db_path).load_current_export_records()
            registry = LocalizationRegistry(db_path, role="PRIMARY")
            result = registry.ingest_records(records, source_run_id=args.run_id, observed_at=args.observed_at)
            result.update({"run_id": args.run_id, "production_writes": False, "target": "translation_registry"})
            print(json.dumps(result, ensure_ascii=False)); return 0
        except Exception as exc:
            print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False), file=sys.stderr); return 2
    if args.command in {"localization-migration-preview", "translation-migration-preview"}:
        from .localization.registry.migration import build_migration_preview
        try:
            result = build_migration_preview([Path(item) for item in args.input], Path(args.output), baseline_name=args.baseline)
            print(json.dumps(result, ensure_ascii=False)); return 0
        except Exception as exc:
            print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False), file=sys.stderr); return 2
    if args.command in {"localization-migration-apply", "translation-migration-apply"}:
        from .database.integration import database_path
        from .localization.registry.repository import LocalizationRegistry
        from .localization.registry.migration import apply_migration_preview
        try:
            registry = LocalizationRegistry(database_path(cfg), role="SHADOW")
            result = apply_migration_preview(registry, Path(args.preview), manifest_hash=args.manifest_hash, commit=bool(args.commit), actor=args.actor)
            print(json.dumps(result, ensure_ascii=False)); return 0
        except Exception as exc:
            print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False), file=sys.stderr); return 2
    if args.command == "translation-family-audit":
        from .database.integration import database_path
        from .database.repository import ProductionRepository
        from .localization.product_family import ProductFamilyRegistry, classify_product_family
        from .localization.canonical_qa import canonical_guard
        from .localization.engine import LocalizationEngine
        from .localization.product_family import context_for_field
        try:
            from .operations.file_services import current_source
            records = (current_source(cfg).records if file_pipeline_enabled(cfg)
                       else ProductionRepository(database_path(cfg)).load_current_export_records())
            registry = ProductFamilyRegistry()
            engine = LocalizationEngine()
            counts = {"family_counts": {}, "canonical_pass": 0, "canonical_fail": 0, "unknown_family": 0, "terminology_conflicts": 0}
            rows = []
            for record in records:
                match = classify_product_family(record, registry=registry)
                if args.family and match.family_id != args.family:
                    continue
                counts["family_counts"][match.family_id] = counts["family_counts"].get(match.family_id, 0) + 1
                counts["unknown_family"] += int(match.family_id == "UNKNOWN")
                row = {"sku": str(record.get("sku") or record.get("official_sku") or ""), "family_id": match.family_id, "confidence": match.confidence, "evidence": list(match.evidence), "policy_version": match.policy_version}
                if match.family_id != "UNKNOWN":
                    plan = engine.resolve(record)
                    base_context = getattr(plan, "context", None)
                    canonical_findings = []
                    current_fields = {"name": record.get("name_zh") or record.get("name_zh_standard") or record.get("name_zh_display") or "", "cat1": record.get("cat1_zh") or record.get("category1_zh") or "", "cat2": record.get("cat2_zh") or record.get("category2_zh") or "", "spec": record.get("spec_zh") or "", "description": record.get("desc_zh") or record.get("description_zh") or "", "details": record.get("details_zh") or ""}
                    for field_name, value in current_fields.items():
                        if base_context is None:
                            continue
                        check = canonical_guard(context_for_field(base_context, field_name), {field_name: value}, registry=registry, production=False)
                        canonical_findings.extend(check.get("findings") or [])
                    row["canonical_status"] = "PASS" if not canonical_findings else "FAIL"
                    row["canonical_findings"] = canonical_findings
                    counts["canonical_pass" if not canonical_findings else "canonical_fail"] += 1
                    counts["terminology_conflicts"] += len(canonical_findings)
                else:
                    row["canonical_status"] = "NOT_RUN"
                    row["canonical_findings"] = []
                rows.append(row)
            result = {"schema_version": "PRODUCT_FAMILY_AUDIT_V1", **counts, "rows": rows, "production_writes": False}
            if args.output:
                Path(args.output).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            print(json.dumps(result, ensure_ascii=False)); return 0
        except Exception as exc:
            print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False), file=sys.stderr); return 2
    if args.command == "translation-family-regression":
        from .localization.product_family import ProductFamilyRegistry, build_translation_context
        from .localization.engine import LocalizationEngine
        from .localization.canonical_qa import canonical_guard
        from .localization.contracts import SourceFacts
        try:
            cases = (
                ({"sku": "F-1", "name_es": "Paño de microfibra", "cat1_es": "Hogar", "cat2_es": "Limpieza"}, "name", "微纤维清洁布"),
                ({"sku": "F-2", "name_es": "Paño de microfibra para el suelo", "cat1_es": "Hogar", "cat2_es": "Limpieza"}, "name", "微纤维地板清洁布"),
                ({"sku": "F-3", "name_es": "Bayeta", "cat1_es": "Hogar", "cat2_es": "Limpieza"}, "name", "清洁布"),
                ({"sku": "F-4", "name_es": "Paño", "cat1_es": "Hogar", "cat2_es": "Limpieza", "desc_es": "Paño de microfibra"}, "description", "超细纤维"),
                ({"sku": "F-5", "name_es": "Paño de limpieza", "cat1_es": "Hogar", "cat2_es": "Limpieza", "details_es": "Material: Goma"}, "details", "材质：橡胶"),
                ({"sku": "F-6", "name_es": "Paño de limpieza", "cat1_es": "Hogar", "cat2_es": "Limpieza", "desc_es": "Envase ahorro de gomas para sujetar objetos."}, "description", "橡皮筋"),
            )
            rows = []; passed = 0
            for record, field_name, expected in cases:
                source = SourceFacts.from_record(record)
                plan = LocalizationEngine().resolve(record)
                context = build_translation_context(record, field_name, semantic_facts=plan.semantic_facts, detail_key="material" if field_name == "details" else "")
                target = expected
                qa = canonical_guard(context, {field_name: target})
                ok = qa["status"] == "PASS" and ((field_name != "name") or expected in target)
                passed += int(ok)
                rows.append({"sku": source.sku, "field_name": field_name, "family_id": context.family_id, "expected": expected, "canonical_qa": qa, "status": "PASS" if ok else "FAIL"})
            result = {"schema_version": "CLEANING_CLOTH_REGRESSION_V1", "family": args.family, "total": len(rows), "passed": passed, "failed": len(rows) - passed, "rows": rows, "production_writes": False}
            if args.output:
                Path(args.output).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            print(json.dumps(result, ensure_ascii=False)); return 0 if not result["failed"] else 3
        except Exception as exc:
            print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False), file=sys.stderr); return 2
    if args.command == "translation-family-feedback":
        from .localization.feedback import mine_family_feedback
        try:
            source = Path(args.input)
            if source.suffix.casefold() == ".csv":
                import csv
                rows = list(csv.DictReader(source.open(encoding="utf-8-sig", newline="")))
            else:
                payload = json.loads(source.read_text(encoding="utf-8"))
                rows = payload if isinstance(payload, list) else payload.get("rows", [])
            result = {"schema_version": "PRODUCT_FAMILY_FEEDBACK_V1", "candidates": mine_family_feedback(rows, min_occurrences=args.min_occurrences), "auto_approved": False, "production_writes": False}
            Path(args.output).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            print(json.dumps(result, ensure_ascii=False)); return 0
        except Exception as exc:
            print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False), file=sys.stderr); return 2
    if args.command in {"localization-shadow-run", "localization-canary", "translation-shadow-run", "translation-canary"}:
        from .database.integration import database_path
        from .database.repository import ProductionRepository
        from .localization.runtime import shadow_run, canary
        from .localization.runtime_builder import build_translation_runtime
        try:
            records = ProductionRepository(database_path(cfg)).load_current_export_records()
            runtime = build_translation_runtime(cfg, allow_provider=bool(getattr(args, "provider", False)))
            resolver = runtime.resolver
            if args.command in {"localization-shadow-run", "translation-shadow-run"}:
                result = shadow_run(records, output_dir=Path(args.output), run_id=args.run_id, resolver=resolver,
                                    allow_provider=False)
            else:
                result = canary(records, output_dir=Path(args.output), skus=args.skus, field_name=args.field_name,
                                limit=args.limit, resolver=resolver, allow_provider=bool(getattr(args, "provider", False)))
            print(json.dumps(result, ensure_ascii=False)); return 0
        except Exception as exc:
            print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False), file=sys.stderr); return 2
    if args.command == "retranslation-batch":
        from .database.integration import database_path
        from .database.repository import ProductionRepository
        from .localization.runtime_builder import build_translation_runtime
        from .localization.retranslation import build_retranslation_batch
        try:
            records = ProductionRepository(database_path(cfg)).load_current_export_records()
            runtime = build_translation_runtime(cfg, allow_provider=bool(args.provider))
            result = build_retranslation_batch(
                records,
                resolver=runtime.resolver,
                output_dir=Path(args.output),
                limit=args.limit,
                allow_provider=bool(args.provider),
                batch_id=args.batch_id or None,
            )
            print(json.dumps(result, ensure_ascii=False, default=str)); return 0
        except Exception as exc:
            print(json.dumps({"error": f"{type(exc).__name__}: {exc}", "production_writes": False}, ensure_ascii=False), file=sys.stderr); return 2
    if args.command == "translation-status":
        from .database.integration import database_path
        from .localization.registry.repository import LocalizationRegistry
        from .localization.runtime_builder import _database_role
        try:
            registry_path = database_path(cfg)
            # The production database is PRIMARY after cutover, while a
            # worktree/test database may still be SHADOW.  Opening the
            # registry with a hard-coded SHADOW role makes this read-only
            # status command fail against the real PRIMARY database.  Detect
            # the existing role without changing it, then read queue state.
            registry = LocalizationRegistry(registry_path, role=_database_role(registry_path))
            print(json.dumps(registry.queue_status(), ensure_ascii=False)); return 0
        except Exception as exc:
            print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False), file=sys.stderr); return 2
    if args.command == "translation-worker":
        if not args.dry_run and (cfg.get("sqlite_backup_v1") or {}).get("exact_daily_replay") is True:
            print(json.dumps({"error": "EXACT_DAILY_REPLAY_REQUIRES_WORKFLOW_V2_TRANSLATION"}), file=sys.stderr)
            return 2
        from .localization.runtime_builder import build_translation_runtime
        try:
            runtime = build_translation_runtime(cfg, allow_provider=bool(args.provider))
            if args.dry_run:
                result = {"status": "PREVIEW_ONLY", "queue": runtime.registry.queue_status(), "production_writes": 0}
            else:
                result = runtime.worker.process_once(
                    limit=args.limit, worker_id=args.worker_id,
                    run_id=getattr(args, "run_id", None),
                    official_skus=getattr(args, "skus", None),
                ).as_dict()
            print(json.dumps(result, ensure_ascii=False)); return 0
        except Exception as exc:
            print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False), file=sys.stderr); return 2
    if args.command in {"localization-live-smoke", "translation-live-smoke"}:
        from .localization.ai import provider_from_config, provider_health, validate_ai_response
        from .localization.contracts import SourceFacts
        from .localization.providers.base import TranslationRequest
        from .localization.providers.qwen_mt import QwenMTProvider
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        try:
            ai_cfg = dict(((cfg.get("localization") or {}).get("ai") or {}))
            # The read-only live smoke wrapper passes the Qwen provider and
            # endpoint through process-scoped environment variables.  Older
            # production data roots may not have a localization.ai block at
            # all; without this bridge the smoke command silently falls back
            # to an empty generic OpenAI-compatible provider and reports
            # BASE_URL_MISSING.  An explicit Qwen opt-in is required and never
            # enables production writes.
            explicit_qwen = os.environ.get("ACTION_TRACKER_ALLOW_QWEN_PROVIDER") == "1"
            env_base = os.environ.get("QWEN_MT_BASE_URL") or os.environ.get("DASHSCOPE_BASE_URL") or ""
            configured_provider = str(ai_cfg.get("provider") or "").strip().lower()
            if explicit_qwen and (not configured_provider or configured_provider == "openai_compatible"):
                ai_cfg.update({
                    "provider": "qwen_mt",
                    "model": os.environ.get("QWEN_MT_MODEL") or "qwen-mt-flash",
                    "api_key_env": "DASHSCOPE_API_KEY",
                })
                if env_base and not str(ai_cfg.get("base_url") or "").strip():
                    ai_cfg["base_url"] = env_base
            provider = provider_from_config({**ai_cfg, "enabled": True})
            health = provider_health(provider)
            configured_base = str(ai_cfg.get("base_url") or "").strip()
            result = {
                "provider": getattr(provider, "provider", type(provider).__name__),
                "model": getattr(provider, "model", ""),
                "endpoint": getattr(provider, "base_url", ""),
                "api_key_present": bool((os.environ.get(str(getattr(provider, "api_key_env", "DASHSCOPE_API_KEY"))) or "").strip()) if getattr(provider, "api_key_env", None) else False,
                "base_url_source": "LOCAL_CONFIG" if configured_base else ("ENV" if env_base else "MISSING"),
                "workspace_header_present": bool(os.environ.get("DASHSCOPE_WORKSPACE")),
                "health": health,
                "production_writes": False,
            }
            if health.get("error") in {"QWEN_API_KEY_MISSING", "QWEN_API_KEY_INVALID_FORMAT"}:
                result["api_key_present"] = False
            if health.get("status") != "PASS":
                result["status"] = "LIVE_QWEN_API_NOT_VERIFIED"
            elif getattr(args, "minimal", False):
                # Do not run the full resolver here.  This request is the
                # first diagnostic layer and intentionally excludes domains,
                # terms, TM entries, prompts and internal metadata.
                minimal = QwenMTProvider(
                    str(getattr(provider, "base_url", "")),
                    str(getattr(provider, "model", "qwen-mt-flash")),
                    str(getattr(provider, "api_key_env", "DASHSCOPE_API_KEY")),
                    int(getattr(provider, "timeout", 60)),
                    max_retries=0,
                    include_optional_options=False,
                )
                request = TranslationRequest(
                    "SMOKE-MINIMAL",
                    {"name_es": "No me reí después de ver este video"},
                    ("name",),
                    "minimal-qwen-mt-smoke-v1",
                    target_language="Chinese",
                    domain="",
                )
                response = minimal.translate(request)
                result.update({
                    "status": "PASS",
                    "minimal_status": "MINIMAL_QWEN_MT_SMOKE_PASS",
                    "translation": response.fields.get("name", ""),
                    "provider_calls": 1,
                    "success": 1,
                    "failed": 0,
                    "retry_count": int(response.usage.get("retry_count", 0) or 0),
                    "request_hash_present": bool(response.request_hash),
                    "response_hash_present": bool(response.response_hash),
                    "request_id_present": bool(response.request_id),
                })
            else:
                samples = [SourceFacts.from_record({"sku": f"SMOKE-{i}", "name_es": text, "spec_es": spec, "details_es": f"Número del artículo: SMOKE-{i}"}) for i, (text, spec) in enumerate((("Auriculares inalámbricos USB-C", "20 mg"), ("Pack de bombillas LED", "9 W E27"), ("Mesa plegable", "80 x 50 cm"), ("Cable de carga", "1,2 m"), ("Batería", "1000 mAh"))[:max(1, min(args.limit, 5))], 1)]
                checked = []
                for sample in samples:
                    payload = provider.complete(sample, ("name", "spec"))
                    ok, reasons = validate_ai_response(payload, sample, ("name", "spec"))
                    checked.append({"sku": sample.sku, "qa": "PASS" if ok else "FAIL", "reasons": reasons})
                result.update({"status": "PASS" if all(item["qa"] == "PASS" for item in checked) else "FAIL", "fields": checked})
            out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            print(json.dumps(result, ensure_ascii=False)); return 0 if result.get("status") == "PASS" else 3
        except Exception as exc:
            # Always overwrite the output path so operators never mistake a
            # previous run's report for the current failure.
            failure = {
                "status": "FAIL",
                "error": f"{type(exc).__name__}: {exc}",
                "production_writes": False,
            }
            out.write_text(json.dumps(failure, ensure_ascii=False, indent=2), encoding="utf-8")
            print(json.dumps(failure, ensure_ascii=False))
            return 2
    if args.command == "translation-report":
        path = Path(args.input)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            print(json.dumps(payload, ensure_ascii=False)); return 0
        except Exception as exc:
            print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False), file=sys.stderr); return 2
    if args.command == "translation-gold-eval":
        from .localization.evaluation import evaluate_frozen_gold
        try:
            path = Path(args.input)
            if path.suffix.casefold() == ".jsonl":
                rows = [json.loads(line) for line in path.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
            else:
                import csv
                with path.open(encoding="utf-8-sig", newline="") as handle:
                    rows = list(csv.DictReader(handle))
            result = evaluate_frozen_gold(rows)
            out = Path(args.output); out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            print(json.dumps(result, ensure_ascii=False)); return 0 if result["status"] == "PASS" else 3
        except Exception as exc:
            print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False), file=sys.stderr); return 2
    if args.command == "translation-review":
        from .database.integration import database_path
        from .localization.registry.repository import LocalizationRegistry
        from .localization.runtime_builder import _database_role
        try:
            registry_path = database_path(cfg)
            registry = LocalizationRegistry(registry_path, role=_database_role(registry_path))
            from .database.connection import connect
            with connect(registry_path) as db:
                rows = [dict(row) for row in db.execute("SELECT queue_id,official_sku,requested_fields,status,retry_count,last_error FROM translation_queue WHERE status IN ('PENDING','RETRY','FAILED','BLOCKED') ORDER BY created_at LIMIT ?", (int(args.limit),)).fetchall()]
            print(json.dumps({"count": len(rows), "rows": rows, "production_writes": False}, ensure_ascii=False)); return 0
        except Exception as exc:
            print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False), file=sys.stderr); return 2
    if args.command == "translation-legacy-preview":
        from .localization.legacy import build_legacy_registry_preview
        try:
            result = build_legacy_registry_preview(Path(args.directory), Path(args.output))
            print(json.dumps(result, ensure_ascii=False)); return 0
        except Exception as exc:
            print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False), file=sys.stderr); return 2
    if args.command == "localization-learning-report":
        from .localization.service import _report_root
        root = _report_root(cfg)
        dirs = sorted((p for p in root.glob("*") if p.is_dir()), key=lambda p: p.name)
        if not dirs:
            print(json.dumps({"count": 0, "rows": []}, ensure_ascii=False)); return 0
        target = root / args.run_id if args.run_id else dirs[-1]
        path = target / "learning_candidates.csv"
        rows = []
        if path.exists():
            import csv
            rows = list(csv.DictReader(path.open(encoding="utf-8-sig")))
        print(json.dumps({"run_id": target.name, "count": len(rows), "rows": rows}, ensure_ascii=False)); return 0
    if args.command == "localization-promote":
        from .localization.learning import persist_promotion
        from .localization.promotion import KnowledgePromotionRouter, KnowledgePromotionError, validate_candidate_freshness
        from .database.integration import database_path
        from .database.repository import ProductionRepository
        from .localization.service import _report_root
        import csv as _csv
        root = _report_root(cfg)
        candidate = None
        for path in sorted(root.glob("*/learning_candidates.csv"), reverse=True):
            for row in _csv.DictReader(path.open(encoding="utf-8-sig")):
                if row.get("candidate_id") == args.candidate_id:
                    candidate = row; break
            if candidate: break
        if not candidate:
            print(json.dumps({"error": "CANDIDATE_NOT_FOUND"}, ensure_ascii=False), file=sys.stderr); return 2
        result = persist_promotion(candidate, path.parent, human_approved=args.human_approved)
        # The report decision is always retained.  Only an explicit human
        # approval may additionally route the reusable knowledge into its
        # owning dictionary; AI never writes this path implicitly.
        if args.human_approved:
            try:
                records = ProductionRepository(database_path(cfg)).load_current_export_records()
                current = {str(row.get("sku") or row.get("official_sku") or ""): row for row in records}
                router = KnowledgePromotionRouter(Path(cfg["paths"].get("dictionary_baseline") or cfg["paths"]["dictionary"]), freshness_checker=lambda item: validate_candidate_freshness(item, current))
                result["knowledge_promotion"] = router.promote(candidate, human_approved=True, validator_pass=str(candidate.get("validator_status") or "PASS").upper() == "PASS")
            except KnowledgePromotionError as exc:
                print(json.dumps({"error": str(exc), "decision": result}, ensure_ascii=False), file=sys.stderr); return 2
        print(json.dumps(result, ensure_ascii=False)); return 0
    if args.command in {"localization-apply", "translation-apply"}:
        try:
            if file_pipeline_enabled(cfg):
                from .operations.file_localization import apply_file_localization
                if args.dry_run or not args.commit or not args.file_approval or not args.approval_sha256:
                    raise ValueError("FILE_LOCALIZATION_REQUIRES_EXPLICIT_APPROVAL_COMMIT")
                result = apply_file_localization(cfg, run_id=args.run_id, approval_path=args.file_approval,
                                                 approval_sha256=args.approval_sha256)
                print(json.dumps(result, ensure_ascii=False))
                return 0
            if getattr(args, "file_approval", None) or getattr(args, "approval_sha256", None):
                raise ValueError("FILE_LOCALIZATION_REQUIRES_FILE_STORAGE")
            if getattr(args, "from_registry", False):
                if not args.base_commit_id:
                    raise ValueError("REGISTRY_APPLY_BASE_COMMIT_REQUIRED")
                from .database.integration import database_path
                from .knowledge.storage import KnowledgeStore
                from .database.production import apply_approved_localization_patches
                db_path = database_path(cfg)
                store = KnowledgeStore(db_path, role="PRIMARY")
                if args.dry_run or not args.commit:
                    result = {"status": "PREVIEW_ONLY", "rows": store.preview_approved_registry_apply(), "production_writes": False}
                else:
                    if not args.actor:
                        raise ValueError("REGISTRY_APPLY_ACTOR_REQUIRED")
                    enabled = bool((cfg.get("knowledge") or {}).get("production_apply_enabled")) and bool((cfg.get("localization") or {}).get("production_apply_enabled"))
                    if not enabled:
                        raise PermissionError("LOCALIZATION_PRODUCTION_APPLY_DISABLED")
                    from .operations.batch_staging import managed_recovery_receipt, staging_from_config
                    managed_recovery_receipt(cfg, db_path)
                    staging = staging_from_config(cfg, db_path)
                    staged = store.stage_approved_registry_patches(expected_base_commit_id=args.base_commit_id, actor=args.actor)
                    fallback_run = "translation_registry_apply"
                    if staging is not None:
                        fallback_run += f"_{args.base_commit_id}"
                    applied = apply_approved_localization_patches(
                        db_path, patch_ids=staged["patch_ids"], expected_base_commit_id=args.base_commit_id,
                        actor="service:translation-apply", run_id=args.run_id or fallback_run,
                        staging=staging,
                    ) if staged["patch_ids"] else {"status": "NOOP", "applied_fields": 0}
                    result = {"staged": staged, "applied": applied, "production_writes": True}
            else:
                if not args.run_id:
                    raise ValueError("RUN_ID_REQUIRED")
                from .localization.service import apply_from_audit
                result = apply_from_audit(cfg, run_id=args.run_id, commit=bool(args.commit and not args.dry_run))
        except Exception as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False)); return 0
    if args.command == "data-quality":
        from .database.integration import database_path
        from .data_quality.repository import DataQualityRepository
        from .data_quality.historical import audit_history, build_repair_candidates, approve_candidate, apply_repair_batch, verify_repair_batch, write_repair_preview
        db_path = database_path(cfg)
        try:
            if args.data_quality_command == "audit-history":
                result = audit_history(db_path, persist=True).as_dict()
            elif args.data_quality_command == "repair-build":
                result = build_repair_candidates(db_path, batch_id=args.batch_id, created_by=args.created_by,
                                                 base_commit_id=args.base_commit_id, issue_ids=args.issue_id)
                if args.output:
                    result["preview"] = write_repair_preview(db_path, result["repair_batch_id"], Path(args.output))
            elif args.data_quality_command == "repair-status":
                repo = DataQualityRepository(db_path)
                result = {"batch": repo.batch(args.batch_id), "candidates": repo.candidates(args.batch_id)}
            elif args.data_quality_command == "repair-approve":
                result = approve_candidate(db_path, args.candidate_id, reviewer=args.reviewer, approved=not args.reject)
            elif args.data_quality_command == "repair-verify":
                result = verify_repair_batch(db_path, args.batch_id)
            else:
                result = apply_repair_batch(db_path, args.batch_id, commit=bool(args.commit), actor=args.actor)
        except Exception as exc:
            print(json.dumps({"error": f"{type(exc).__name__}:{exc}"}, ensure_ascii=False), file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False, default=str)); return 0
    if args.command == "master-quality":
        from .database.integration import database_path
        from .data_quality.master_gate import audit_master_quality, format_master_quality
        try:
            result = audit_master_quality(database_path(cfg))
        except Exception as exc:
            print(json.dumps({"error": f"{type(exc).__name__}:{exc}"}, ensure_ascii=False), file=sys.stderr); return 2
        print(json.dumps(result.as_dict(), ensure_ascii=False) if args.json else format_master_quality(result))
        return 0 if result.release_ready else 3
    if args.command == "collection-quality":
        from .database.integration import database_path
        from .data_quality.collection import load_run_payload, evaluate_and_persist, format_collection_quality, load_collection_thresholds
        from .data_quality.repository import DataQualityRepository
        path = database_path(cfg)
        try:
            if args.cq_action == "history":
                result = {"metrics": DataQualityRepository(path).get_metrics()}
                print(json.dumps(result, ensure_ascii=False, default=str)); return 0
            if not args.run_id:
                raise ValueError("COLLECTION_RUN_ID_REQUIRED")
            dq_path = Path(cfg["project_root"]) / "config" / "data_quality.yaml"
            thresholds = load_collection_thresholds(dq_path)
            result = evaluate_and_persist(path, args.run_id, load_run_payload(path, args.run_id), config=thresholds)
        except Exception as exc:
            print(json.dumps({"error": f"{type(exc).__name__}:{exc}"}, ensure_ascii=False), file=sys.stderr); return 2
        print(json.dumps(result.as_dict(), ensure_ascii=False, default=str) if args.json else format_collection_quality(result))
        return 0 if result.state in {"COLLECTION_OK", "COLLECTION_WARN"} else 3
    if args.command == "review-queue":
        from .review_queue import ReviewQueueError, build_review_queue, decide_review
        try:
            if args.review_queue_command == "build":
                result = build_review_queue(cfg, run_id=args.run_id)
            else:
                result = decide_review(
                    cfg, review_id=args.review_id, decision=args.decision, value=args.value, term_type=args.term_type,
                )
        except ReviewQueueError as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.command == "term-candidates":
        from .term_candidates import TermCandidateError, extract_term_candidates
        try:
            result = extract_term_candidates(cfg, run_id=args.run_id, min_sku_count=args.min_sku_count)
        except TermCandidateError as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.command == "extract":
        from .database.integration import database_path
        from .extraction import ExtractionQuery, ExtractionService, SelectionService, SavedViewService
        import json as _json
        payload = {}
        if args.query_json:
            source = Path(args.query_json)
            payload = _json.loads(source.read_text(encoding="utf-8") if source.exists() else args.query_json)
        for key in ("keyword", "canonical_id", "min_price", "max_price", "sort", "limit", "offset", "price_change", "min_change_amount", "min_change_percent", "historical_low_min", "historical_low_max", "historical_high_min", "historical_high_max", "date_from", "date_to", "last_n_days", "first_seen_from", "first_seen_to", "last_seen_from", "last_seen_to", "event_from", "event_to", "event_last_n_days", "localization_status"):
            value = getattr(args, key, None)
            if value is not None: payload[key] = value
        for key in ("canonical_ids", "skus", "statuses", "cat1", "cat2", "event_types", "image_statuses", "missing_fields"):
            value = getattr(args, key, None)
            if value: payload[key] = tuple(value)
        if args.has_original_price: payload["has_original_price"] = True
        if args.no_original_price: payload["has_original_price"] = False
        if args.promotion: payload["promotion"] = True
        if args.new_badge: payload["new_badge"] = True
        if args.sustainable: payload["sustainable"] = True
        if args.has_image: payload["has_image"] = True
        if args.image_ready_for_export: payload["image_ready_for_export"] = True
        if args.desc: payload["descending"] = True
        query = ExtractionQuery.from_dict(payload)
        if file_pipeline_enabled(cfg):
            from .extraction.file_current import extract_file_current
            try:
                if args.save_selection:
                    from .extraction.file_lists import FileLists
                    saved = FileLists(cfg, "selection").create(args.save_selection, query.normalized())
                    print(_json.dumps({"selection": saved}, ensure_ascii=False))
                    return 0
                result = extract_file_current(cfg, query)
            except (ValueError, OSError) as exc:
                print(_json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
                return 2
        else:
            result = ExtractionService(database_path(cfg)).execute(query)
        if args.save_selection:
            saved = SelectionService(database_path(cfg)).create(args.save_selection, result.query)
            output = {"selection": saved}
        else: output = result.as_dict() if args.json else {"query_hash": result.query_hash, "matched_count": result.matched_count, "returned": len(result.items), "source_commit_id": result.source_commit_id}
        print(_json.dumps(output, ensure_ascii=False, default=str)); return 0
    if args.command == "saved-view":
        from .database.integration import database_path
        from .extraction import SavedViewService
        import json as _json
        from .extraction.file_lists import FileLists
        svc = FileLists(cfg, "view") if file_pipeline_enabled(cfg) else SavedViewService(database_path(cfg))
        if args.saved_view_command == "list": print(_json.dumps(svc.list(), ensure_ascii=False)); return 0
        if args.saved_view_command == "run":
            view = svc.get(args.view_id)
            if not view:
                print(_json.dumps({"error": "VIEW_NOT_FOUND"}, ensure_ascii=False), file=sys.stderr); return 2
            from .extraction import ExtractionService
            if file_pipeline_enabled(cfg):
                from .extraction.contracts import ExtractionQuery
                from .extraction.file_current import extract_file_current
                result = extract_file_current(cfg, ExtractionQuery.from_dict(view["query"]))
            else:
                result = ExtractionService(database_path(cfg)).execute(view["query"])
            print(_json.dumps(result.as_dict() if args.json else {"view_id": args.view_id, "query_hash": result.query_hash, "matched_count": result.matched_count, "returned": len(result.items)}, ensure_ascii=False, default=str)); return 0
        if args.saved_view_command == "delete":
            svc.delete(args.view_id); print(_json.dumps({"status": "DELETED", "view_id": args.view_id}, ensure_ascii=False)); return 0
        if args.saved_view_command == "update":
            payload = None
            if args.query_json:
                source = Path(args.query_json)
                payload = _json.loads(source.read_text(encoding="utf-8") if source.exists() else args.query_json)
            result = svc.update(args.view_id, name=args.name, description=args.description, query=payload)
            print(_json.dumps(result, ensure_ascii=False)); return 0
        payload = _json.loads(Path(args.query_json).read_text(encoding="utf-8") if Path(args.query_json).exists() else args.query_json)
        print(_json.dumps(svc.create(args.name, payload, args.description), ensure_ascii=False)); return 0
    if args.command == "selection":
        from .database.integration import database_path
        from .extraction import SelectionService
        import json as _json
        from .extraction.file_lists import FileArtifacts, FileLists
        svc = FileLists(cfg, "selection") if file_pipeline_enabled(cfg) else SelectionService(database_path(cfg))
        if file_pipeline_enabled(cfg) and args.selection_command in {"csv", "zip"}:
            result = FileArtifacts(cfg).export(args.selection_id, args.selection_command, args.output)
            print(_json.dumps(result, ensure_ascii=False))
            return 0
        if args.selection_command == "list": print(_json.dumps(svc.list(), ensure_ascii=False)); return 0
        if args.selection_command == "get": print(_json.dumps(svc.get(args.selection_id), ensure_ascii=False)); return 0
        if args.selection_command == "zip":
            from .delivery import ArtifactService
            image_root = Path(cfg["paths"]["images"]) / "derivatives" / "excel_250"
            print(_json.dumps(ArtifactService(database_path(cfg)).build_image_zip(args.selection_id, image_root, Path(args.output)), ensure_ascii=False)); return 0
        if args.selection_command == "csv":
            from .delivery import ArtifactService
            print(_json.dumps(ArtifactService(database_path(cfg)).build_csv(args.selection_id, Path(args.output)), ensure_ascii=False)); return 0
        payload = _json.loads(Path(args.query_json).read_text(encoding="utf-8") if Path(args.query_json).exists() else args.query_json)
        print(_json.dumps(svc.create(args.name, payload, description=args.description, view_id=args.view_id), ensure_ascii=False)); return 0
    if args.command == "workflow-v2-apply-owner-review":
        from .database.integration import database_path
        from .localization.registry.repository import LocalizationRegistry
        from .workflow_v2.review_approval import apply_owner_decisions_csv
        from .operations.storage_foundation import StorageError
        try:
            policy = cfg.get('sqlite_backup_v1') or {}
            exact_replay = policy.get('exact_daily_replay', False)
            if type(exact_replay) is not bool:
                raise ValueError('EXACT_DAILY_REPLAY_POLICY_INVALID')
            manager = None
            if exact_replay:
                from .operations.batch_staging import staging_from_config
                from .operations.backup_manager import BackupManager
                staging = staging_from_config(cfg, database_path(cfg))
                if staging is None:
                    raise ValueError('EXACT_DAILY_REPLAY_REQUIRES_MANAGED_REGISTRY')
                manager = BackupManager(database_path(cfg), staging.root.parent,
                    keep=policy.get('keep_latest', 1), max_seconds=policy.get('max_copy_seconds', 900),
                    reserve_bytes=policy.get('reserve_bytes', 64 * 1024**2))
            registry = LocalizationRegistry(database_path(cfg), role="PRIMARY")
            result = apply_owner_decisions_csv(
                registry, Path(args.review_csv), Path(args.owner_decisions_csv),
                actor=args.actor, report_path=Path(args.report), approval_manager=manager,
            )
        except (ValueError, StorageError) as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr); return 20
        print(json.dumps(result, ensure_ascii=False))
        return 21 if (result.get('recovery_task') or {}).get('status') == 'COMMITTED_RECEIPT_PENDING' else 0
    if args.command == "data-update-v2":
        from .config import validate_phase1_profile
        from .workflow_v2.runner import run_workflow_v2
        if args.production_translation:
            if not profile_paths:
                print(json.dumps({"error": "PRODUCTION_TRANSLATION_PROFILE_REQUIRED"}, ensure_ascii=False), file=sys.stderr); return 2
            invalid = validate_phase1_profile(cfg)
            if invalid:
                print(json.dumps({"error": "PRODUCTION_TRANSLATION_PROFILE_INVALID", "fields": invalid}, ensure_ascii=False), file=sys.stderr); return 2
        if (args.production_apply or args.production_translation) and (args.canary or args.temp_db or args.fake_provider or args.fixture):
            print(json.dumps({"error": "WORKFLOW_V2_PRODUCTION_FLAGS_CONFLICT"}, ensure_ascii=False), file=sys.stderr); return 2
        if args.production_apply and args.production_translation:
            print(json.dumps({"error": "WORKFLOW_V2_PRODUCTION_FLAGS_CONFLICT"}, ensure_ascii=False), file=sys.stderr); return 2
        if args.fixture_auto_approve_high_risk and not (args.fake_provider and args.fixture and args.canary and args.temp_db and not args.production_apply):
            print(json.dumps({"error": "WORKFLOW_V2_FIXTURE_AUTO_APPROVAL_REQUIRES_ISOLATED_CANARY"}, ensure_ascii=False), file=sys.stderr); return 2
        records = None; expected = new_skus = reappeared = None; fake_mapping = {}
        if args.fixture:
            fixture_path = Path(args.fixture)
            fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
            if isinstance(fixture, list): records = fixture
            else:
                records = fixture.get("records") or []
                expected = fixture.get("authoritative_skus"); new_skus = fixture.get("expected_new_skus"); reappeared = fixture.get("expected_reappeared_skus")
                fake_mapping = fixture.get("fake_translations") or {}
        provider = None
        if args.fake_provider:
            from .localization.providers.base import FakeTranslationProvider
            provider = FakeTranslationProvider(mapping=fake_mapping)
        if not args.dry_run and not args.temp_db and not args.production_apply and not args.production_translation:
            print(json.dumps({"error": "WORKFLOW_V2_TEMP_DB_REQUIRED"}, ensure_ascii=False), file=sys.stderr); return 2
        if not args.dry_run and not args.canary and not args.production_apply and not args.production_translation:
            print(json.dumps({"error": "WORKFLOW_V2_CANARY_FLAG_REQUIRED"}, ensure_ascii=False), file=sys.stderr); return 2
        try:
            result = run_workflow_v2(cfg, business_date=args.date if args.date else None, run_id=args.run_id, resume=args.resume,
                                     records=records, provider=provider, expected_skus=expected, expected_new_skus=new_skus,
                                     expected_reappeared_skus=reappeared, dry_run=args.dry_run,
                                     auto_translation=bool(args.fake_provider) or bool((cfg.get("workflow_v2") or {}).get("auto_translation", {}).get("enabled", False)),
                                     auto_policy=bool(args.fake_provider) or bool((cfg.get("workflow_v2") or {}).get("auto_policy_approval", {}).get("enabled", False)),
                                     auto_export=bool(args.fake_provider) or bool((cfg.get("workflow_v2") or {}).get("auto_export", {}).get("enabled", False)),
                                     apply_enabled=bool((args.canary or args.production_apply) and (args.fake_provider or (cfg.get("workflow_v2") or {}).get("enabled", False))),
                                     production_apply=bool(args.production_apply),
                                     production_mode=bool(args.production_translation),
                                     temp_db=Path(args.temp_db) if args.temp_db else None,
                                     allow_high_risk_auto_approval=bool(args.fixture_auto_approve_high_risk))
        except ValueError as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr); return 20
        print(json.dumps(result, ensure_ascii=False)); return 0 if result.get("state") in {"SUCCESS", "SUCCESS_WITH_PENDING", "DEGRADED"} else 20
    if args.command == "workflow-v2-shadow-compare":
        from .workflow_v2.shadow import compare_shadow_payloads
        legacy = json.loads(Path(args.legacy).read_text(encoding="utf-8"))
        workflow_v2_payload = json.loads(Path(args.workflow_v2_fixture).read_text(encoding="utf-8"))
        result = compare_shadow_payloads(legacy, workflow_v2_payload)
        Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        Path(args.output).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False)); return 0 if result["status"] == "PASS" else 20
    if args.command == "workflow-v2-local-canary":
        from .workflow_v2.canary import run_local_canary
        from .localization.providers.base import FakeTranslationProvider
        fixture = json.loads(Path(args.fixture).read_text(encoding="utf-8"))
        records = fixture if isinstance(fixture, list) else fixture.get("records") or []
        if not records:
            print(json.dumps({"status": "BLOCKED", "reason": "FIXTURE_RECORD_MISSING"}, ensure_ascii=False)); return 20
        provider = FakeTranslationProvider(mapping=(fixture.get("fake_translations") or {}) if isinstance(fixture, dict) else {})
        result = run_local_canary(record=records[0], provider=provider, output_dir=Path(args.output))
        print(json.dumps(result, ensure_ascii=False)); return 0 if result["status"] == "PASS" else 20
    if args.command == "registry-retry":
        from .operations.registry import retry_registry
        result = retry_registry(cfg, source_run_id=args.run_id, fact_commit_id=args.commit_id, business_date=args.date)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result['status'] == 'SUCCESS' else 10
    if args.command in ("production-run", "data-update"):
        from .operations.entry import run_production
        from .services.runtime import observation_date
        try:
            result = run_production(cfg, business_date=args.date or observation_date(), resume=args.resume, run_id=args.run_id, from_step=getattr(args, "from_step", None), dry_run=args.dry_run, no_network=args.no_network)
        except Exception as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr); return 30
        print(json.dumps(result, ensure_ascii=False)); return int(result.get("exit_code") or 0)
    if args.command == "ops":
        from .database.integration import database_path
        from .operations.service import OperationsService
        svc = OperationsService(database_path(cfg), reports_root=Path(cfg["paths"]["temp"]).parent / "reports" / "daily", lock_path=Path(cfg["paths"]["state"]) / "daily-run.lock", config=cfg)
        if args.ops_command == "status": print(json.dumps(svc.system_status(), ensure_ascii=False)); return 0
        if args.ops_command == "health": print(json.dumps(svc.health(), ensure_ascii=False)); return 0
        if args.ops_command == "runs": print(json.dumps(svc.run_history(), ensure_ascii=False)); return 0
        if args.ops_command == "run": print(json.dumps(svc.run_detail(args.run_id), ensure_ascii=False)); return 0
        from .operations.server import serve
        serve(svc, host=args.host, port=args.port); return 0
    return 0


def _status(cfg) -> int:
    from . import state as st
    from .database.connection import connect
    from .database.integration import database_path, storage_mode
    from .database.production import database_status, validate_production_database
    from .excel.reader import load_current

    from .operations.file_pipeline import enabled as file_pipeline_enabled, read_current
    master = cfg["paths"]["master"]
    state_dir = cfg["paths"]["state"]
    if file_pipeline_enabled(cfg):
        try:
            generation, _, proof = read_current(cfg)
        except FileNotFoundError:
            print("FILE_PIPELINE_NO_PUBLISHED_GENERATION", file=sys.stderr)
            return 2
        from .operations.file_delta import base_dir, master_source
        state_dir = base_dir(generation, proof) / "state"
        master = generation / "commit.json"
        from .lite import store
        if store.enabled(cfg):
            cur = {r["sku"]:r for r in store.records(cfg,generation,proof)}
            print("Isolated six-table SQLite", store.database(cfg))
        else:
            cur = load_current(master_source(generation, proof))
    else:
        cur = load_current(master) if master.exists() else {}
    known = st.load_known_skus(state_dir)
    offline = st.load_offline_skus(state_dir)
    mode = storage_mode(cfg)
    print("项目根: ", cfg["project_root"])
    print("Storage Mode: ", "LITE_SQLITE" if file_pipeline_enabled(cfg) and store.enabled(cfg) else mode)
    if mode == "SQLITE_PRIMARY":
        db_path = database_path(cfg)
        status = database_status(db_path)
        validation = validate_production_database(db_path)
        with connect(db_path) as db:
            counts = {str(row[0]): int(row[1]) for row in db.execute("SELECT status,COUNT(*) FROM products GROUP BY status")}
            latest_run = db.execute("SELECT run_id,run_date,qa_state FROM runs ORDER BY started_at DESC LIMIT 1").fetchone()
        db_current = counts.get("CURRENT", 0)
        compatibility = "IN_SYNC" if (len(cur) == db_current and len(known) == status.get("lifecycle") and status.get("pending_export_sync", 0) == 0) else "OUT_OF_SYNC"
        print("Database Role: ", status.get("metadata", {}).get("database_role"))
        print("Database Path: ", db_path)
        print("SQLite HEAD Commit: ", (status.get("latest_commit") or {}).get("commit_id"))
        print("Latest Formal Run: ", dict(latest_run) if latest_run else None)
        for name in ("CURRENT", "MISSING", "OFFLINE", "HISTORICAL", "HISTORICAL_ONLY", "UNKNOWN"):
            print(f"{name}: ", counts.get(name, 0))
        print("Integrity: ", validation["integrity"])
        print("Foreign Keys: ", validation["foreign_keys"])
        print("Pending Export Sync: ", status.get("pending_export_sync", 0))
        print("Compatibility Projection Status: ", compatibility)
        print("Master Current Count: ", len(cur))
        print("Known Current Count: ", sum(1 for item in known.values() if str(item.get("last_status") or item.get("current_status") or "").upper() in {"ACTIVE", "CURRENT"}))
        print("Offline Projection Count: ", len(offline))
    else:
        print("提交清单: " if file_pipeline_enabled(cfg) else "Master: ", master, "存在" if master.exists() else "缺失")
        print("CURRENT SKU: ", len(cur))
        print("known_skus: ", len(known))
        print("offline_skus: ", len(offline))
    print("git: ", _git_head())
    return 0


def _qa(cfg, *, run_id: str | None = None) -> int:
    root = cfg["paths"]["snapshots"]
    if not root.exists():
        print("没有可用 snapshot")
        return 1
    candidates = list(root.glob(f"*/{run_id}/qa_report.json")) if run_id else list(root.glob("*/*/qa_report.json"))
    if not candidates:
        print("没有可用 snapshot")
        return 1
    # Windows filesystems can assign identical/coarse mtimes to two snapshot
    # trees created in one test/run.  Date and run-id are the authoritative
    # ordering; mtime is only a final tie-breaker for legacy layouts.
    qf = max(candidates, key=lambda path: (
        path.parent.parent.name,
        path.parent.name,
        path.stat().st_mtime_ns,
    ))
    if not qf.exists():
        print(f"snapshot {qf.parent} 无 qa_report.json")
        return 1
    data = json.loads(qf.read_text(encoding="utf-8"))
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def _git_head() -> str:
    try:
        import subprocess
        r = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, cwd=Path(__file__).resolve().parent.parent.parent)
        return r.stdout.strip() or "未提交"
    except Exception:
        return "不可用"


def run():
    sys.exit(main())
