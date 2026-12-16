"""File-backed daily commit boundary for the independently enabled Excel pipeline."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import uuid
from datetime import date
from pathlib import Path

from ..excel.reader import ES_MAP, ZH_MAP, read_sheet_as_records
from ..services.runtime import RunLock

_CONTRACT = "ACTION_FILE_DAILY_V1"
_RUN_ID = re.compile(r"\d{4}-\d{2}-\d{2}_[a-f0-9]{12}")
_FILES = {
    "master": "Action_Master.xlsx",
    "known": "state/known_skus.csv",
    "offline": "state/offline_skus.csv",
    "translations": "state/translation_state.csv",
}
_SNAPSHOT_FILES = ("run_report.json", "qa_report.json", "products_normalized.csv")
_DELTA_FILE = "sku_delta.csv"
_DETAIL_FILES = ("product_updates.csv", "listing_products.csv", "detail_fetch.jsonl")
_APPROVALS_FILE = "localization_approvals.json"
_PATCH_FILE = "localization_patch.json"


def enabled(cfg: dict) -> bool:
    return (cfg.get("file_pipeline") or {}).get("enabled") is True


def _root(cfg: dict) -> Path:
    if not enabled(cfg) or str(cfg["storage"]["mode"]).upper() != "EXCEL_PRIMARY":
        raise ValueError("FILE_PIPELINE_REQUIRES_EXCEL_PRIMARY")
    if (cfg.get("sqlite_backup_v1") or {}).get("enabled") is not False:
        raise ValueError("FILE_PIPELINE_REQUIRES_SQLITE_BACKUP_DISABLED")
    root = Path(cfg["project_root"]).resolve()
    protected = ("F:/ActionSKUTracker", "F:/Action_Master", "F:/按日期整理")
    if any(root.is_relative_to(Path(path).resolve()) for path in protected):
        raise ValueError("FILE_PIPELINE_REQUIRES_ISOLATED_DATA_ROOT")
    for name, path in cfg["paths"].items():
        if isinstance(path, Path) and not path.resolve().is_relative_to(root):
            raise ValueError(f"FILE_PIPELINE_PATH_OUTSIDE_DATA_ROOT:{name}")
    if not Path(cfg["browser"]["profile_dir"]).resolve().is_relative_to(root):
        raise ValueError("FILE_PIPELINE_BROWSER_PROFILE_NOT_ISOLATED")
    return root / "runtime" / "file_pipeline"


def _digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def _json(path: Path) -> dict:
    content = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(content, dict):
        raise ValueError(f"FILE_PIPELINE_INVALID_JSON:{path.name}")
    return content


def _write_json(path: Path, body: dict) -> None:
    temp = path.with_name(f".{uuid.uuid4().hex[:16]}.tmp")
    try:
        with temp.open("x", encoding="utf-8") as f:
            json.dump(body, f, ensure_ascii=False, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _matching_files(base: Path, expected: dict, names) -> None:
    if set(expected) != set(names):
        raise ValueError("FILE_PIPELINE_INCOMPLETE_MANIFEST")
    for name in names:
        path = base / name
        if not path.is_file() or path.resolve() != path or _digest(path) != expected[name]:
            raise ValueError(f"FILE_PIPELINE_FILE_CHANGED:{name}")


def _ids(rows: list[dict]) -> set[str]:
    ids = [str(row.get("sku") or "").strip() for row in rows]
    if not ids or "" in ids or len(ids) != len(set(ids)):
        raise ValueError("FILE_PIPELINE_INVALID_SKU_SET")
    return set(ids)


def _check_master(path: Path, expected_count: int) -> None:
    es = _ids(read_sheet_as_records(path, "02_SKU_ES_CURRENT", ES_MAP))
    zh = _ids(read_sheet_as_records(path, "01_SKU_ZH_CURRENT", ZH_MAP))
    if es != zh or len(es) != expected_count:
        raise ValueError("FILE_PIPELINE_MASTER_SKU_PARITY_FAILED")


def verify_generation(generation, manifest, names):
    from .file_delta import base_dir, master_source
    base = base_dir(generation, manifest)
    files = manifest["files"]
    if base == generation:
        return _matching_files(generation, files, names)
    if set(files) != set(names) or not _RUN_ID.fullmatch(manifest["run_id"]):
        raise ValueError("FILE_PIPELINE_INCOMPLETE_MANIFEST")
    states = [name for name in _FILES.values() if name != _FILES["master"]]
    other = [name for name in names if name not in _FILES.values()]
    _matching_files(base, {k: files[k] for k in states}, states)
    _matching_files(generation, {k: files[k] for k in other}, other)
    master_source(generation, manifest)


def read_current(cfg: dict) -> tuple[Path, Path, dict]:
    """Resolve the published generation and reject incomplete or changed proof."""
    root = _root(cfg)
    if cfg["file_pipeline"].get("lite_database") is True:
        from ..lite.store import head
        pointer = head(cfg)
    else:
        pointer = _json(root / "current.json")
    return read_generation(cfg, pointer)


def read_generation(cfg, pointer):
    root = _root(cfg)
    run_id = pointer.get("run_id")
    if pointer.get("contract") != _CONTRACT or not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        raise ValueError("FILE_PIPELINE_POINTER_INVALID")
    generation_id = pointer.get("generation_id", run_id)
    if not isinstance(generation_id, str) or not re.fullmatch(re.escape(run_id) + r"(?:_zh_[a-f0-9]{20})?", generation_id):
        raise ValueError("FILE_PIPELINE_GENERATION_ID_INVALID")
    generation = root / "generations" / generation_id
    if generation.resolve() != generation:
        raise ValueError("FILE_PIPELINE_GENERATION_ALIAS")
    manifest_path = generation / "commit.json"
    if manifest_path.resolve() != manifest_path or _digest(manifest_path) != pointer.get("manifest_sha256"):
        raise ValueError("FILE_PIPELINE_MANIFEST_CHANGED")
    manifest = _json(manifest_path)
    if (manifest.get("contract") != _CONTRACT or manifest.get("run_id") != run_id or manifest.get("date") != run_id[:10]
            or manifest.get("generation_id", run_id) != generation_id):
        raise ValueError("FILE_PIPELINE_COMMIT_IDENTITY_INVALID")
    snapshot = Path(cfg["paths"]["snapshots"]) / manifest["date"] / run_id
    names = [*_FILES.values(), *(name for name in (_APPROVALS_FILE, _PATCH_FILE) if name in manifest["files"])]
    if generation_id != run_id and not {_APPROVALS_FILE, _PATCH_FILE}.issubset(names):
        raise ValueError("FILE_PIPELINE_REVISION_EVIDENCE_MISSING")
    verify_generation(generation, manifest, names)
    snapshot_files = manifest["snapshot_files"]
    names = (*_SNAPSHOT_FILES, _DELTA_FILE) if _DELTA_FILE in snapshot_files else _SNAPSHOT_FILES
    names = (*names, *(n for n in _DETAIL_FILES if n in snapshot_files))
    _matching_files(snapshot, snapshot_files, names)
    return generation, snapshot, manifest


def run_file_daily(cfg: dict, *, business_date: str) -> dict:
    """Run real collection and publish Master + state together after existing QA."""
    from ..orchestrator.daily import run_daily
    from .file_collection_quality import review_collection

    if date.fromisoformat(business_date).isoformat() != business_date:
        raise ValueError("FILE_PIPELINE_INVALID_DATE")
    root = _root(cfg)
    run_id = f"{business_date}_{uuid.uuid4().hex[:12]}"
    lock = RunLock(Path(cfg["paths"]["state"]))
    lock.acquire(run_id, command="file-production-run")
    try:
        prior_metrics = ()
        previous = None
        approvals = None
        lite = cfg["file_pipeline"].get("lite_database") is True
        if lite:
            from ..lite.store import database, check_seed
        if (root / "current.json").exists() or (lite and database(cfg).exists()):
            prior, _, manifest = read_current(cfg)
            previous = manifest
            if lite:
                check_seed(cfg, prior, manifest)
            if business_date == manifest["date"]:
                return {"run_id": manifest["run_id"], "state": "ALREADY_COMMITTED", "exit_code": 0}
            if business_date < manifest["date"]:
                raise ValueError("FILE_PIPELINE_DATE_BEFORE_CURRENT")
            from .file_delta import base_dir, master_source
            seed = {key: base_dir(prior, manifest) / relative for key, relative in _FILES.items()}
            seed["master"] = master_source(prior, manifest)
            prior_metrics = manifest.get("collection_history", ())
            if _APPROVALS_FILE in manifest["files"]:
                approvals = prior / _APPROVALS_FILE
        else:
            seed = {"master": Path(cfg["paths"]["master"])}
            seed.update({key: Path(cfg["paths"]["state"]) / Path(relative).name
                         for key, relative in _FILES.items() if key != "master"})

        stage = root / "generations" / run_id
        stage.mkdir(parents=True, exist_ok=False)
        for key, relative in _FILES.items():
            destination = stage / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            if not isinstance(seed[key], Path):
                with destination.open("xb") as output:
                    shutil.copyfileobj(seed[key], output)
            elif seed[key].is_file():
                shutil.copyfile(seed[key], destination)
            elif key == "translations":
                destination.write_text("", encoding="utf-8")
            else:
                raise FileNotFoundError(seed[key])
        paths = {**cfg["paths"], "master": stage / _FILES["master"],
                 "state": stage / "state", "temp": stage / "temp", "backups": stage / "backups"}
        for name in ("temp", "backups"):
            paths[name].mkdir()
        result = run_daily({**cfg, "paths": paths}, dry_run=False, fetch_details=True,
                           business_date=business_date, workflow_run_id=run_id, _skip_lock=True)
        outcome = {"run_id": run_id, "qa": result["qa"]["state"],
                   "commit_status": result["commit_status"], "snapshot_dir": result["snapshot_dir"]}
        if result["qa"]["passed"] is not True or result["commit_status"] != "FULL_COMMIT":
            return {**outcome, "state": "BLOCKED", "exit_code": 20}
        snapshot = Path(result["snapshot_dir"])
        count = result["run_report"]["today_sku"]
        _check_master(paths["master"], count)
        quality, history = review_collection(cfg, result["run_report"], prior_metrics=prior_metrics)
        outcome["collection_quality"] = quality.state
        if quality.state not in {"COLLECTION_OK", "COLLECTION_WARN"}:
            return {**outcome, "state": "BLOCKED", "exit_code": 20,
                    "commit_status": "FILE_COLLECTION_QUALITY_BLOCKED"}
        files = list(_FILES.values())
        if approvals is not None:
            shutil.copyfile(approvals, stage / _APPROVALS_FILE)
            files.append(_APPROVALS_FILE)
        manifest = {"contract": _CONTRACT, "collection_history": history, "run_id": run_id, "date": business_date,
                    "sku_count": count, "files": {name: _digest(stage / name) for name in files},
                    "snapshot_files": {name: _digest(snapshot / name) for name in (
                        *_SNAPSHOT_FILES, _DELTA_FILE, *(f for f in _DETAIL_FILES if (snapshot / f).is_file()))}}
        _write_json(stage / "commit.json", manifest)
        pointer = {"contract": _CONTRACT, "run_id": run_id, "manifest_sha256": _digest(stage / "commit.json")}
        if lite:
            from ..lite.store import publish
            outcome["lite"] = publish(cfg, pointer, parent=previous)
        else:
            _write_json(root / "current.json", pointer)
        return {**outcome, "state": "SUCCESS", "sku_count": count, "exit_code": 0,
                "master": str(paths["master"])}
    finally:
        lock.release()
