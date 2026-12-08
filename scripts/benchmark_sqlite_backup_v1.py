"""Benchmark verified SQLite rotation and independent restore on an isolated candidate."""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import shutil
import time
from datetime import date, timedelta
from pathlib import Path

from action_tracker.database.connection import connect
from action_tracker.database.storage_ledger import initialize_storage_ledger
from action_tracker.operations.backup_manager import BackupManager
from action_tracker.operations.backup_restore import BackupRestoreManager
from action_tracker.operations.storage_foundation import read_database, sha256_file


def peak_working_set() -> int | None:
    if os.name != "nt":
        return None
    from ctypes import wintypes

    class ProcessMemoryCounters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
            (name, ctypes.c_size_t) for name in (
                "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage",
                "PagefileUsage", "PeakPagefileUsage",
            )
        ]

    kernel = ctypes.WinDLL("kernel32")
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    get_info = ctypes.WinDLL("psapi").GetProcessMemoryInfo
    get_info.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessMemoryCounters), wintypes.DWORD]
    data = ProcessMemoryCounters()
    data.cb = ctypes.sizeof(data)
    if not get_info(kernel.GetCurrentProcess(), ctypes.byref(data), data.cb):
        raise ctypes.WinError()
    return data.PeakWorkingSetSize


def allocated_bytes(path: Path) -> int:
    if os.name != "nt":
        return path.stat().st_blocks * 512
    from ctypes import wintypes

    get_size = ctypes.WinDLL("kernel32", use_last_error=True).GetCompressedFileSizeW
    get_size.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
    get_size.restype = wintypes.DWORD
    high = wintypes.DWORD()
    ctypes.set_last_error(0)
    low = get_size(str(path), ctypes.byref(high))
    if low == 0xFFFFFFFF and ctypes.get_last_error():
        raise ctypes.WinError(ctypes.get_last_error())
    return (high.value << 32) | low


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--historical-backup", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--archive-lab", type=Path, required=True)
    args = parser.parse_args()
    fixture = args.historical_backup.resolve(strict=True)
    work = args.work.resolve()
    archive = args.archive_lab.resolve()
    if work == archive or work.is_relative_to(archive) or archive.is_relative_to(work):
        raise ValueError("BENCHMARK_ROOTS_MUST_BE_INDEPENDENT")
    if not fixture.is_file() or fixture.is_relative_to(work) or fixture.is_relative_to(archive):
        raise ValueError("BENCHMARK_REQUIRES_HISTORICAL_FIXTURE")
    historical_receipt = Path(str(fixture) + ".asset.json")
    receipt = json.loads(historical_receipt.read_text(encoding="utf-8"))
    if fixture == Path(receipt["source"]).resolve() or receipt.get("integrity") != "PASS":
        raise ValueError("BENCHMARK_REQUIRES_VERIFIED_HISTORICAL_FIXTURE")
    work.mkdir(parents=True, exist_ok=False)
    archive.mkdir(parents=True, exist_ok=False)

    evidence: dict = {"historical_fixture": str(fixture), "fixture_bytes": fixture.stat().st_size,
                      "scope": "isolated backup rotation and baseline restoration", "timings": {}}

    def report(state: str) -> None:
        evidence["state"] = state
        evidence["peak_working_set_bytes"] = peak_working_set()
        path = work / "benchmark.json"
        temporary = work / ".benchmark.json.tmp"
        temporary.write_text(json.dumps(evidence, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, path)
        print(state, flush=True)

    def timed(key, callback):
        report(key)
        start = time.monotonic()
        result = callback()
        evidence["timings"][key] = round(time.monotonic() - start, 2)
        return result

    original_hash = timed("VERIFY_FIXTURE", lambda: sha256_file(fixture))
    if original_hash != receipt["sha256"]:
        raise ValueError("BENCHMARK_FIXTURE_HASH_MISMATCH")
    with read_database(fixture, immutable=True):
        pass
    candidate = work / "isolated-primary.sqlite3"
    timed("CLONE_CLOSED_BACKUP", lambda: shutil.copyfile(fixture, candidate))
    if timed("VERIFY_ISOLATED_CLONE", lambda: sha256_file(candidate)) != original_hash:
        raise ValueError("BENCHMARK_CLONE_HASH_MISMATCH")
    with connect(candidate) as db:
        db.execute("BEGIN IMMEDIATE")
        initialize_storage_ledger(db)
    evidence["primary_allocated_bytes"] = allocated_bytes(candidate)
    manager = BackupManager(candidate, archive)
    now = date.today()
    first = timed("BUILD_FIRST_BACKUP", lambda: manager.run(now))
    first_allocated = allocated_bytes(manager._paths(first["backup_id"])[1])
    second = timed("ROTATE_BACKUP", lambda: manager.run(now + timedelta(days=1)))
    second_allocated = allocated_bytes(manager._paths(second["backup_id"])[1])
    evidence["archive_allocated_bytes_steady"] = second_allocated
    evidence["archive_two_snapshots_bytes"] = first_allocated + second_allocated
    evidence["remaining_archive_sqlite_files"] = len(list((archive / "backups").glob("*.sqlite3")))
    restored = timed("RESTORE_AND_VERIFY", lambda: BackupRestoreManager(manager, work / "recovery")
                     .restore("candidate.sqlite3"))
    evidence["restore"] = restored
    report("PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
