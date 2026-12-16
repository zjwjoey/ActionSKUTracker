"""File-only operations over a sealed observation, never a second fact store."""
from pathlib import Path

from .file_collection_quality import review_collection
from .file_pipeline import _json, _root, read_current


COMMANDS = frozenset({
    "data-update", "production-run", "daily-run", "status", "qa", "export", "export-template1", "extract",
    "export-history", "dictionary-enrich", "dictionary-coverage", "localization-audit", "localization-enrich",
    "localization-apply", "collection-quality", "master-quality", "ops", "research-release-audit",
    "image-sync", "image-status", "term-candidates", "review-queue", "localization-learning-report",
    "translation-family-audit", "translation-family-regression", "translation-gold-eval", "translation-report",
    "saved-view", "selection", "detail-retry",
})


def current_source(cfg):
    from ..exporting.profiles import load_profile
    from ..exporting.service import resolve_formal_source
    _, _, proof = read_current(cfg)
    return resolve_formal_source(cfg, export_date=proof["date"], requested_run_id=proof["run_id"],
                                 profile=load_profile(cfg, language="es", no_images=True))


def check_file_command(cfg, args):
    root = _root(cfg)
    if root.resolve() != root:
        raise ValueError("FILE_PIPELINE_ROOT_ALIAS")
    for key in ("asset_root", "manifest_path", "derivative_root", "staging_root"):
        value = cfg.get("images", {}).get(key)
        if value and not (root.parents[1] / value).resolve().is_relative_to(root.parents[1]):
            raise ValueError("FILE_IMAGE_ROOT_OUTSIDE_PROJECT")
    if args.command == "image-sync":
        cfg["images"] = dict(cfg.get("images") or {})
        hosts = cfg["images"].get("allowed_hosts") or ["asset.action.com"]
        if not set(hosts) <= {"asset.action.com", "www.action.com"}:
            raise ValueError("FILE_IMAGE_HOST_NOT_ALLOWED")
        cfg["images"]["allowed_hosts"] = hosts
    if args.command == "review-queue" and args.review_queue_command != "build":
        raise ValueError("FILE_REVIEW_PROMOTION_REQUIRES_APPROVAL")
    if args.command in ("term-candidates", "review-queue", "detail-retry"):
        _, _, proof = read_current(cfg)
        if args.run_id and args.run_id != proof["run_id"]:
            raise ValueError("FILE_SOURCE_NOT_CURRENT")
    if args.command in ("translation-family-audit", "translation-family-regression", "translation-gold-eval"):
        if args.output and not Path(args.output).resolve().is_relative_to(Path(cfg["paths"]["exports"]).resolve()):
            raise ValueError("FILE_REPORT_REQUIRES_EXPORT_DIRECTORY")


def audit(cfg, args):
    generation, snapshot, proof = read_current(cfg)
    run = proof["run_id"]
    if getattr(args, "run_id", None) and args.run_id != run:
        raise ValueError("FILE_SOURCE_NOT_CURRENT")
    report = _json(snapshot / "run_report.json")
    qa = _json(snapshot / "qa_report.json")
    if report["run_id"] != run or report.get("dry_run") is not False or report.get("commit_status") != "FULL_COMMIT":
        raise ValueError("FILE_SOURCE_NOT_COMMITTED")
    history = [r for r in proof.get("collection_history", ()) if r["run_id"] != run]
    quality, metrics = review_collection(cfg, report, prior_metrics=history)
    ok = quality.state in ("COLLECTION_OK", "COLLECTION_WARN") and qa["passed"] is True
    if args.command == "collection-quality":
        return ({"metrics": metrics} if args.cq_action == "history" else quality.as_dict()), ok
    if args.command == "master-quality":
        from .file_release import audit_file_master
        source = current_source(cfg)
        result = audit_file_master(cfg, source.records, run_id=run, source_commit_id=source.source_commit_id)
        return result, result["release_ready"] and ok
    if args.command == "ops":
        if args.ops_command not in ("health", "status", "run"):
            raise ValueError("FILE_OPS_REQUIRES_CURRENT_RUN")
        return {"run_id": run, "state": "HEALTHY" if ok else "DEGRADED", "scope": "FILE_COLLECTION",
                "current_sku": proof["sku_count"], "generation_id": generation.name, "qa": qa["state"],
                "collection_quality": quality.state, "active_lock": (cfg["paths"]["state"] / "daily-run.lock").exists()}, ok
    raise ValueError("UNSUPPORTED_FILE_AUDIT")
