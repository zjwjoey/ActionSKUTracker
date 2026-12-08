"""Classify Kopia filesystem roots without connecting to or modifying repositories."""
from __future__ import annotations

import argparse
import csv
import json
import os
import stat
from collections import defaultdict
from pathlib import Path

from action_tracker.operations.storage_foundation import sha256_file
from benchmark_sqlite_backup_v1 import allocated_bytes


_CONFIGS = {"repository.config", "repository.config.json"}
_MARKERS = {"kopia.repository", "kopia.repository.f", "kopia.blobcfg.f"}
_FIELDS = (
    "path", "classification", "marker_path", "marker_sha256", "files", "logical_bytes",
    "allocated_bytes", "unresolved_entries", "config_count", "configs", "disposition",
)
_FILE_FIELDS = (
    "repository_root", "path", "file_id", "volume_device", "links", "created_at_ns",
    "modified_at_ns", "size_bytes", "allocated_bytes", "sha256", "status",
)


def _reparse(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT or
                stat.S_ISLNK(info.st_mode))


def _measure(path: Path, file_rows: list[dict] | None = None, *, hash_files: bool = False) -> dict:
    stack = [path]
    identities = set()
    count = logical = allocated = unresolved = 0
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    file = Path(entry.path)
                    try:
                        info = file.stat(follow_symlinks=False)
                        status = None
                        if _reparse(info):
                            unresolved += 1
                            status = "REPARSE_POINT_RETAIN"
                        elif stat.S_ISDIR(info.st_mode):
                            stack.append(file)
                        elif stat.S_ISREG(info.st_mode):
                            key = (info.st_dev, info.st_ino)
                            count += 1
                            logical += info.st_size
                            physical = allocated_bytes(file)
                            if info.st_ino == 0 or key not in identities:
                                allocated += physical
                                identities.add(key)
                            if file_rows is not None:
                                digest = sha256_file(file) if hash_files else None
                                after = file.stat(follow_symlinks=False)
                                stable = not _reparse(after) and (
                                    info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_nlink,
                                ) == (
                                    after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_nlink,
                                )
                                if not stable:
                                    unresolved += 1
                                    status = "FILE_CHANGED_DURING_INSPECTION"
                                else:
                                    file_rows.append({"repository_root": str(path), "path": str(file),
                                        "file_id": info.st_ino, "volume_device": info.st_dev,
                                        "links": info.st_nlink, "created_at_ns": getattr(info, "st_birthtime_ns", None),
                                        "modified_at_ns": info.st_mtime_ns, "size_bytes": info.st_size,
                                        "allocated_bytes": physical, "sha256": digest,
                                        "status": "HARDLINK_REQUIRES_REVIEW" if info.st_nlink != 1
                                        else "RETAIN_PENDING_CLEARANCE"})
                        if status and file_rows is not None:
                            file_rows.append({"repository_root": str(path), "path": str(file), "status": status})
                    except OSError:
                        unresolved += 1
                        if file_rows is not None:
                            file_rows.append({"repository_root": str(path), "path": str(file),
                                              "status": "FILE_INSPECTION_UNRESOLVED"})
        except OSError:
            unresolved += 1
            if file_rows is not None:
                file_rows.append({"repository_root": str(path), "path": str(current),
                                  "status": "DIRECTORY_UNREADABLE"})
    return {"files": count, "logical_bytes": logical, "allocated_bytes": allocated,
            "unresolved_entries": unresolved}


def classify(paths: list[Path], volume_root: Path, *, file_rows: list[dict] | None = None,
             hash_files: bool = False) -> list[dict]:
    volume_root = volume_root.resolve(strict=True)
    configs = defaultdict(list)
    markers = {}
    findings = []
    for path in sorted({p.resolve() for p in paths}):
        if not path.is_relative_to(volume_root):
            findings.append({"path": str(path), "classification": "PATH_OUTSIDE_INVENTORY_SCOPE"})
        elif path.name.lower() in _CONFIGS:
            try:
                storage = json.loads(path.read_text(encoding="utf-8-sig"))["storage"]
                if storage["type"] != "filesystem":
                    findings.append({"path": str(path), "classification": "NON_FILESYSTEM_CONFIG"})
                    continue
                raw = Path(storage["config"]["path"])
                if not raw.is_absolute():
                    raise ValueError("relative storage path")
                root = raw.resolve()
                if not root.is_relative_to(volume_root):
                    findings.append({"path": str(path), "classification": "FILESYSTEM_ROOT_OUTSIDE_SCOPE"})
                    continue
                configs[root].append(str(path))
            except (OSError, ValueError, KeyError, TypeError):
                findings.append({"path": str(path), "classification": "CONFIG_UNRESOLVED"})
        elif path.name.lower() in _MARKERS:
            markers[path.parent] = path

    for root in sorted(set(configs) | set(markers)):
        direct = root / "kopia.repository.f"
        legacy = root / "kopia.repository"
        marker = direct if direct.is_file() else legacy if legacy.is_file() and (root / ".shards").is_file() else None
        detail = {"path": str(root), "config_count": len(configs[root]),
                  "configs": json.dumps(configs[root], ensure_ascii=False)}
        if marker is None:
            marker = markers.get(root)
            classification = "SESSION_CACHE_MARKER" if not configs[root] and root.name.lower() == "cache" else "KOPIA_ROOT_UNRESOLVED"
        else:
            classification = "KOPIA_FILESYSTEM_REPOSITORY"
            detail.update(_measure(root, file_rows, hash_files=hash_files))
        if marker is not None:
            detail["marker_path"] = str(marker)
            try:
                if marker.resolve() != marker:
                    raise OSError("marker is a link")
                detail["marker_sha256"] = sha256_file(marker)
            except OSError:
                classification = "KOPIA_MARKER_UNRESOLVED"
        findings.append({**detail, "classification": classification})
    return [{**row, "disposition": "RETAIN_PENDING_REFERENCE_AND_RECOVERY_CLEARANCE"} for row in findings]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--paths", action="append", type=Path, required=True)
    parser.add_argument("--volume", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--files-output", type=Path)
    parser.add_argument("--hash-files", action="store_true")
    args = parser.parse_args()
    if args.hash_files and args.files_output is None:
        parser.error("--hash-files requires --files-output")
    paths = [Path(line) for file in args.paths for line in file.read_text(encoding="utf-8-sig").splitlines() if line]
    file_rows = [] if args.files_output is not None else None
    rows = classify(paths, args.volume, file_rows=file_rows, hash_files=args.hash_files)
    if args.files_output is not None:
        with args.files_output.open("x", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=_FILE_FIELDS)
            writer.writeheader()
            writer.writerows(file_rows)
    with args.output.open("x", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    print(json.dumps({"findings": len(rows), "repositories": sum(
        row["classification"] == "KOPIA_FILESYSTEM_REPOSITORY" for row in rows
    )}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
