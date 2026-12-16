"""Build a new compact copy of ONE verified daily chain. Does not switch roots."""
import argparse
import json
import os
import shutil
from pathlib import Path

from action_tracker.config import load_settings
from action_tracker.operations.file_delta import MASTER, write_delta
from action_tracker.operations.file_pipeline import (
    _APPROVALS_FILE, _PATCH_FILE, _FILES, _digest, _root, _json, read_current, verify_generation,
)


def compact(cfg, target):
    src = _root(cfg)
    target = Path(target).resolve()
    if target.exists() or target.is_relative_to(Path(cfg["project_root"]).resolve()):
        raise ValueError("NEW_ISOLATED_ROOT_REQUIRED")
    for path in ("F:/ActionSKUTracker", "F:/Action_Master", "F:/按日期整理"):
        if target.is_relative_to(Path(path).resolve()):
            raise ValueError("PROTECTED_ROOT")
    pointer = _json(src / "current.json")
    head, snapshot, current = read_current(cfg)
    run = current["run_id"]
    output = target / "runtime/file_pipeline"
    dest = output / "generations"
    base = dest / run
    source = src / "generations"
    chain = {}
    for path in source.glob(run + "*"):
        manifest = path / "commit.json"
        if path.resolve() == path and manifest.is_file() and manifest.resolve() == manifest:
            chain[_digest(manifest)] = path
    versions = []
    expected = pointer["manifest_sha256"]
    while True:
        folder = chain[expected]
        doc = _json(folder / "commit.json")
        if (folder in versions or doc["run_id"] != run or doc["date"] != current["date"]
                or doc["snapshot_files"] != current["snapshot_files"]
                or folder.name != doc.get("generation_id", run)):
            raise ValueError("REVISION_CHAIN_INVALID")
        names = list(_FILES.values())
        if folder.name != run:
            names.extend([_PATCH_FILE, _APPROVALS_FILE])
            if (folder.name != run + "_zh_" + doc["files"][_PATCH_FILE][:20]
                    or doc["parent_manifest_sha256"] != _json(folder / _PATCH_FILE)["base_manifest_sha256"]):
                raise ValueError("PATCH_BINDING_CHANGED")
        elif _APPROVALS_FILE in doc["files"]:
            names.append(_APPROVALS_FILE)
        verify_generation(folder, doc, names)
        versions.append(folder)
        if folder.name == run:
            break
        expected = doc["parent_manifest_sha256"]
    if head != versions[0]:
        raise ValueError("HEAD_CHANGED")
    target.mkdir(parents=True)
    sizes = []
    for folder in reversed(versions):
        doc = _json(folder / "commit.json")
        copy = dest / folder.name
        copy.mkdir(parents=True)
        logical = 0
        for name in ("commit.json", *doc["files"]):
            item = folder / name
            logical += item.stat().st_size
            if copy != base and name == MASTER:
                write_delta(copy, base, item.read_bytes(), doc["files"][MASTER])
            elif copy == base or name not in _FILES.values():
                (copy / name).parent.mkdir(exist_ok=True)
                shutil.copyfile(item, copy / name)
        if _digest(copy / "commit.json") != _digest(folder / "commit.json"):
            raise ValueError("MANIFEST_CHANGED")
        verify_generation(copy, doc, doc["files"])
        sizes.append({"generation": folder.name, "original": logical, "compact": sum(
            p.stat().st_size for p in copy.rglob("*") if p.is_file()), "master_sha256": doc["files"][MASTER]})
    snap = target / "runtime/snapshots" / current["date"] / run
    snap.mkdir(parents=True)
    for item in snapshot.iterdir():
        if item.is_file() and item.resolve() == item:
            shutil.copyfile(item, snap / item.name)
            if _digest(item) != _digest(snap / item.name):
                raise ValueError("SNAPSHOT_CHANGED")
    if pointer != _json(src / "current.json"):
        raise ValueError("HEAD_CHANGED")
    from action_tracker.operations.file_pipeline import _write_json
    _write_json(output / "current.json", pointer)
    candidate = {**cfg, "project_root": target, "browser": {"profile_dir": target / "browser"},
                 "paths": {"snapshots": target / "runtime/snapshots"}}
    if read_current(candidate)[2] != current:
        raise ValueError("COMPACT_READBACK_MISMATCH")
    return {"root": str(target), "rows": current["sku_count"], "versions": sizes,
            "original_bytes": sum(v["original"] for v in sizes), "compact_bytes": sum(v["compact"] for v in sizes)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--new-root", type=Path, required=True)
    options = parser.parse_args()
    print(json.dumps(compact(load_settings(overlay_paths=[os.environ["ACTION_TRACKER_CONFIG_PROFILE"]]),
                             options.new_root), ensure_ascii=False, indent=2))
