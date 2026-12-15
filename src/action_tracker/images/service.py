from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..exporting.profiles import load_profile
from ..exporting.service import resolve_formal_source
from .sync import ImageSyncService


def sync_formal_current(cfg: dict[str, Any], *, export_date: str, run_id: str | None = None, skus=None) -> dict[str, Any]:
    """Synchronize images for a formal CURRENT source only."""
    profile = load_profile(cfg, language="es", no_images=True)
    source = resolve_formal_source(cfg, export_date=export_date, requested_run_id=run_id, profile=profile)
    from ..lite import store
    if skus:
        from dataclasses import replace
        selected = set(skus)
        subset = tuple(r for r in source.records if r["sku"] in selected)
        if not store.enabled(cfg) or len(subset)!=len(selected):
            raise ValueError("LITE_IMAGE_SELECTION_INVALID")
        source = replace(source,records=subset)
    image_cfg = cfg.get("images") or {}
    root = Path(cfg["paths"]["images"])
    service = ImageSyncService(
        asset_root=_resolve(cfg, image_cfg.get("asset_root"), root / "assets"),
        staging_root=_resolve(cfg, image_cfg.get("staging_root"), root / "staging"),
        derivative_root=_resolve(cfg, image_cfg.get("derivative_root"), root / "derivatives"),
        manifest_path=_resolve(cfg, image_cfg.get("manifest_path"), root / "manifests" / "image_manifest.csv"),
        timeout_seconds=int(image_cfg.get("timeout_seconds", 20)),
        max_retries=int(image_cfg.get("max_retries", 3)),
        download_workers=int(image_cfg.get("download_workers", 1)),
        allowed_hosts=image_cfg.get("allowed_hosts") or (),
    )
    rows = [{"sku": r.get("sku"), "canonical_id": r.get("canonical_id"), "image_url": r.get("image_url")} for r in source.records]
    if store.enabled(cfg):
        for row,record in zip(rows,source.records):
            # Only reuse a legacy original already bound to this SQL observation.
            row["_verified_original"] = (record.get("image_path"),record.get("image_sha256"))
            if "web_placeholder_image_" in str(row["image_url"]).lower():
                row["image_url"] = None
    if store.enabled(cfg):
        service.downloader = _guarded_download(service.downloader)
    result = service.sync(rows, run_id=source.run_id)
    if store.enabled(cfg):
        if service.downloader.interrupted.is_set():
            raise ValueError("IMAGE_ACCESS_INTERRUPTED")
        result["lite_bound"] = store.bind_images(cfg,source,service.manifest)
    report_path = root / "reports" / "image_sync" / f"{source.run_id}.json"
    if skus:
        import hashlib
        tag = hashlib.sha256(",".join(sorted(set(skus))).encode()).hexdigest()[:12]
        report_path = report_path.with_suffix("."+tag+".json")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    if str((cfg.get("storage") or {}).get("mode") or "EXCEL_PRIMARY").upper() == "SQLITE_PRIMARY":
        from ..database.integration import database_path
        from ..database.production import persist_image_manifest
        result["sqlite_image_sync"] = persist_image_manifest(database_path(cfg), service.manifest.path)
    report_path.write_text(json.dumps({**result, "source_kind": source.kind, "export_date": export_date}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    result["report"] = str(report_path)
    return result


def _guarded_download(download):
    from threading import Event
    from urllib.error import HTTPError
    interrupted = Event()

    def checked(url,timeout):
        if interrupted.is_set():
            raise PermissionError("IMAGE_ACCESS_INTERRUPTED")
        try:
            payload = download(url,timeout)
        except HTTPError as exc:
            if exc.code in {401,403,429}:
                interrupted.set()
                raise PermissionError(f"IMAGE_ACCESS_LIMIT:{exc.code}") from exc
            raise
        snippet = payload[:4096].lower().lstrip()
        if snippet.startswith((b"<html",b"<!doctype html")) or b"cf-chl-" in snippet:
            interrupted.set()
            raise PermissionError("IMAGE_ACCESS_CHALLENGE")
        return payload
    checked.interrupted = interrupted
    return checked


def image_status(cfg: dict[str, Any]) -> dict[str, Any]:
    image_cfg = cfg.get("images") or {}
    root = Path(cfg["paths"]["images"])
    from .assets import ImageManifest
    manifest = ImageManifest(_resolve(cfg, image_cfg.get("manifest_path"), root / "manifests" / "image_manifest.csv"))
    counts: dict[str, int] = {}
    for record in manifest.records.values():
        key = "AVAILABLE" if record.available else (
            "DERIVATIVE_FAILED" if record.derivative_status == "FAILED" else record.download_status
        )
        counts[key] = counts.get(key, 0) + 1
    return {"total": len(manifest.records), "counts": counts, "manifest": str(manifest.path)}


def _resolve(cfg: dict[str, Any], raw: Any, fallback: Path) -> Path:
    if not raw:
        return fallback
    path = Path(str(raw))
    return path if path.is_absolute() else Path(cfg["project_root"]) / path
