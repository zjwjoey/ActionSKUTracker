"""Inventory database and repository signatures across a volume without deleting anything."""
from __future__ import annotations

import argparse
import csv
import json
import os
import stat
import time
from pathlib import Path

from action_tracker.operations.backup_manager import _exclusive_lock

SQLITE_HEADER = b"SQLite format 3\0"
_ARCHIVE_HEADERS = (b"PK\x03\x04", b"7z\xbc\xaf\x27\x1c", b"Rar!\x1a\x07", b"\x1f\x8b")
_KOPIA_METADATA = {"kopia.repository", "kopia.repository.f", "kopia.blobcfg", "kopia.blobcfg.f",
                   "kopia.maintenance", "repository.config", "repository.config.json"}


def candidates(root: Path, output: Path, *, small_archives_only: bool = False,
               resume: bool = False) -> dict:
    root = root.resolve(strict=True)
    output.mkdir(parents=True, exist_ok=True)
    with _exclusive_lock(output / "inventory.lock"):
        return _scan(root, output, small_archives_only=small_archives_only, resume=resume)


def _publish(path: Path, value: dict, *, durable: bool = False) -> None:
    pending = path.with_suffix(".tmp")
    with pending.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2)
        if durable:
            stream.flush()
            os.fsync(stream.fileno())
    os.replace(pending, path)


def _scan(root: Path, output: Path, *, small_archives_only: bool, resume: bool) -> dict:
    report = output / "inventory-progress.json"
    checkpoint = output / "inventory-checkpoint.json"
    counts = dict(directories=0, regular_files=0, headers_read=0, signatures=0,
                  archive_containers=0, unreadable=0, reparse_points=0)
    started = time.monotonic()
    last_saved = started
    last_checkpoint = started
    active_directory = root
    root_info = root.stat()
    binding = {"root": str(root), "volume_device": root_info.st_dev, "root_id": root_info.st_ino,
               "scope": "SMALL_ARCHIVE_SUPPLEMENT" if small_archives_only else "FULL"}

    def save(state: str) -> None:
        _publish(report, {"state": state, **binding, "active_directory": str(active_directory),
                          **counts, "pending_directories": len(stack),
                          "elapsed_seconds": round(time.monotonic() - started, 2)})

    stack = [root]
    prior = None
    if resume:
        prior = json.loads(checkpoint.read_text(encoding="utf-8"))
        if prior.get("binding") != binding or prior.get("contract") != "ACTION_INVENTORY_CHECKPOINT_V1":
            raise ValueError("INVENTORY_CHECKPOINT_SCOPE_MISMATCH")
        stack = [Path(path) for path in prior["pending"]]
        if any(not path.is_absolute() or ".." in path.parts or not path.is_relative_to(root) for path in stack):
            raise ValueError("INVENTORY_CHECKPOINT_PATH_OUTSIDE_ROOT")
        if set(prior["counts"]) != set(counts):
            raise ValueError("INVENTORY_CHECKPOINT_COUNTS_INVALID")
        counts = prior["counts"]
    mode = "r+" if resume else "x"
    with (output / "signatures.csv").open(mode, encoding="utf-8-sig", newline="") as table, \
            (output / "scan-exceptions.jsonl").open(mode, encoding="utf-8", newline="") as exceptions:
        records = csv.writer(table)
        if prior is None:
            records.writerow(("path", "kind", "size_bytes", "created_at_ns", "modified_at_ns",
                              "volume_device", "file_id", "links"))
        else:
            streams = ((table, prior["csv_bytes"]), (exceptions, prior["exception_bytes"]))
            if any(type(offset) is not int or not 0 <= offset <= os.fstat(stream.fileno()).st_size
                   for stream, offset in streams):
                raise ValueError("INVENTORY_CHECKPOINT_EVIDENCE_TRUNCATED")
            for stream, offset in streams:
                stream.seek(offset)
                stream.truncate()

        def persist_checkpoint() -> None:
            nonlocal last_checkpoint
            for stream in (table, exceptions):
                stream.flush()
                os.fsync(stream.fileno())
            _publish(checkpoint, {"contract": "ACTION_INVENTORY_CHECKPOINT_V1", "binding": binding,
                                  "counts": counts, "pending": [str(path) for path in stack],
                                  "csv_bytes": os.fstat(table.fileno()).st_size,
                                  "exception_bytes": os.fstat(exceptions.fileno()).st_size},
                     durable=True)
            last_checkpoint = time.monotonic()

        def error(path: Path, kind: str, detail: str) -> None:
            counts[kind] += 1
            exceptions.write(json.dumps({"path": str(path), "kind": kind,
                                         "detail": detail}, ensure_ascii=False) + "\n")

        def inspect(path: Path, info: os.stat_result) -> None:
            counts["regular_files"] += 1
            if small_archives_only and not len(SQLITE_HEADER) <= info.st_size < 512:
                return
            if not small_archives_only and path.name.lower() in _KOPIA_METADATA:
                kind = "KOPIA_METADATA_CANDIDATE"
            elif info.st_size >= len(SQLITE_HEADER):
                with path.open("rb") as handle:
                    header = handle.read(16)
                counts["headers_read"] += 1
                if info.st_size >= 512 and header == SQLITE_HEADER:
                    kind = "SQLITE_SIGNATURE"
                elif header.startswith(_ARCHIVE_HEADERS):
                    kind = "ARCHIVE_SIGNATURE_UNINSPECTED"
                    counts["archive_containers"] += 1
                else:
                    return
            else:
                return
            # Windows DirEntry.stat() can omit volume, identity and link count.
            info = path.stat(follow_symlinks=False)
            counts["signatures"] += 1
            records.writerow((str(path), kind, info.st_size,
                              getattr(info, "st_birthtime_ns", None), info.st_mtime_ns,
                              info.st_dev, info.st_ino, info.st_nlink))

        def update_progress() -> None:
            nonlocal last_saved
            if time.monotonic() - last_saved >= 10:
                table.flush()
                exceptions.flush()
                save("RUNNING")
                last_saved = time.monotonic()

        if prior is None:
            persist_checkpoint()
        save("RUNNING")
        while stack:
            directory = stack.pop()
            active_directory = directory
            try:
                info = directory.lstat()
                if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                        or stat.S_ISLNK(info.st_mode)):
                    error(directory, "reparse_points", "Queued directory became a reparse point")
                    continue
                with os.scandir(directory) as entries:
                    counts["directories"] += 1
                    for entry in entries:
                        path = Path(entry.path)
                        try:
                            info = entry.stat(follow_symlinks=False)
                            if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                                    or stat.S_ISLNK(info.st_mode)):
                                error(path, "reparse_points", os.readlink(path) if path.is_symlink() or path.is_junction()
                                      else "Windows reparse point")
                            elif stat.S_ISDIR(info.st_mode):
                                stack.append(path)
                            elif stat.S_ISREG(info.st_mode):
                                inspect(path, info)
                        except OSError as exc:
                            error(path, "unreadable", str(exc))
                        update_progress()
            except OSError as exc:
                error(directory, "unreadable", str(exc))
            update_progress()
            if time.monotonic() - last_checkpoint >= 10:
                persist_checkpoint()
        persist_checkpoint()
    save("INITIAL_SIGNATURE_PASS_FINISHED")
    return counts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--small-archives-only", action="store_true",
                        help="Supplement a previous scan that skipped files smaller than 512 bytes.")
    args = parser.parse_args()
    print(json.dumps(candidates(args.root, args.output, small_archives_only=args.small_archives_only,
                                resume=args.resume), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
