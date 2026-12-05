"""Physical inventory and serialized admission for the isolated V5 storage scope."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, asdict
import os
from pathlib import Path
import shutil
import time

from .backup_sets import safe_path


TEN_GB = 10_000_000_000


class CapacityExceeded(RuntimeError):
    def __init__(self, reason: str, report: dict):
        super().__init__(reason)
        self.report = report


def allocated_bytes(path: Path, stat) -> int:
    if os.name != "nt":
        return stat.st_blocks * 512
    import ctypes
    from ctypes import wintypes as w

    class FileStandardInfo(ctypes.Structure):
        _fields_ = [("allocation", ctypes.c_longlong), ("length", ctypes.c_longlong),
                    ("links", w.DWORD), ("delete_pending", w.BOOLEAN), ("directory", w.BOOLEAN)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, ctypes.c_void_p, w.DWORD, w.DWORD, w.HANDLE]
    create.restype = w.HANDLE
    query = kernel.GetFileInformationByHandleEx
    query.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
    query.restype = w.BOOL
    kernel.CloseHandle.argtypes = [w.HANDLE]
    # FILE_READ_ATTRIBUTES, share R/W/delete, OPEN_EXISTING, OPEN_REPARSE_POINT.
    native = str(path)
    if not native.startswith("\\\\?\\"):
        native = "\\\\?\\UNC\\" + native[2:] if native.startswith("\\\\") else "\\\\?\\" + native
    handle = create(native, 0x80, 7, None, 3, 0x00200000, None)
    if handle == w.HANDLE(-1).value:
        error = ctypes.WinError(ctypes.get_last_error())
        error.filename = str(path)
        raise error
    try:
        data = FileStandardInfo()
        if not query(handle, 1, ctypes.byref(data), ctypes.sizeof(data)):
            raise ctypes.WinError(ctypes.get_last_error())
        return data.allocation
    finally:
        kernel.CloseHandle(handle)


@dataclass(frozen=True)
class Usage:
    physical_bytes: int = 0
    logical_bytes: int = 0
    charged_bytes: int = 0
    files: int = 0


def measure(root: Path) -> Usage:
    """Include all files in the declared scope, including unknown controls and sidecars."""
    root = safe_path(root, file=False)
    if not root.is_dir():
        raise ValueError("V5_CAPACITY_SCOPE_NOT_DIRECTORY")
    for attempt in range(5):
        try:
            return _measure(root)
        except FileNotFoundError:
            # SQLite can unlink a zero-length WAL/SHM as a reader closes.
            # Re-scan from the root so an unstable inventory cannot admit work.
            if attempt == 4:
                raise
            time.sleep(0.01 * (attempt + 1))


def _measure(root: Path) -> Usage:
    seen = set()
    physical = logical = charged = count = 0
    stack = [root]
    while stack:
        path = safe_path(stack.pop(), file=False)
        if path.is_dir():
            stack.extend(path.iterdir())
            continue
        stat = path.stat()
        if not path.is_file() or not stat.st_ino:
            raise ValueError("V5_CAPACITY_UNMEASURABLE_FILE")
        identity = (stat.st_dev, stat.st_ino)
        if identity in seen:
            continue
        seen.add(identity)
        allocated = allocated_bytes(path, stat)
        physical += allocated
        logical += stat.st_size
        charged += max(stat.st_size, allocated)
        count += 1
    return Usage(physical, logical, charged, count)


class Budget:
    """A cooperative application budget, not a volume quota."""

    maximum = TEN_GB

    def __init__(self, root: Path, *, limit: int = TEN_GB, lock_path: Path | None = None):
        self.root = safe_path(root, file=False)
        if not self.root.is_dir() or type(limit) is not int or not 0 < limit <= self.maximum:
            raise ValueError("V5_CAPACITY_SCOPE_OR_LIMIT_INVALID")
        self.limit = limit
        self.lock_path = safe_path(lock_path, file=False) if lock_path is not None else self.root / "capacity.lock"

    @staticmethod
    def _validate(peak: int, final: int):
        if type(peak) is not int or type(final) is not int or not 0 <= final <= peak:
            raise ValueError("V5_CAPACITY_RESERVATION_INVALID")

    def inspect(self, *, peak: int = 0, final: int = 0) -> dict:
        self._validate(peak, final)
        used = measure(self.root)
        return {
            "root": str(self.root), **asdict(used), "limit_bytes": self.limit,
            "task_peak_reservation_bytes": peak, "task_final_reservation_bytes": final,
            "projected_peak_bytes": used.charged_bytes + peak,
            "projected_final_bytes": used.charged_bytes + final,
            "volume_free_bytes": shutil.disk_usage(self.root).free,
        }

    @contextmanager
    def admit(self, *, peak: int, final: int):
        from .storage_v5_epoch import epoch_lock

        self._validate(peak, final)
        # A crash releases the OS lock. Its surviving files remain charged.
        with epoch_lock(self.lock_path):
            report = self.inspect(peak=peak, final=final)
            if report["projected_peak_bytes"] > self.limit:
                raise CapacityExceeded("V5_SCOPE_CAPACITY_EXCEEDED", report)
            if report["volume_free_bytes"] < peak:
                raise CapacityExceeded("V5_VOLUME_FREE_SPACE_INSUFFICIENT", report)
            reservation = Reservation(self, report)
            yield reservation
            try:
                reservation.check()
            except CapacityExceeded as error:
                if reservation.committed_head is not None:
                    raise CapacityExceeded("V5_COMMIT_COMPLETED_CAPACITY_OVERAGE",
                                           {**error.report, "committed_head": reservation.committed_head}) from error
                raise
            if reservation.current["charged_bytes"] > report["projected_final_bytes"]:
                if reservation.committed_head is not None:
                    raise CapacityExceeded("V5_COMMIT_COMPLETED_CAPACITY_OVERAGE",
                                           {**reservation.current, "committed_head": reservation.committed_head})
                raise CapacityExceeded("V5_FINAL_RESERVATION_EXCEEDED", reservation.current)


class Reservation:
    def __init__(self, budget: Budget, report: dict):
        self.budget = budget
        self.admission = report
        self.current = report
        self.observed_peak_bytes = report["charged_bytes"]
        self.committed_head = None

    def check(self, *, additional: int = 0):
        self.current = self.budget.inspect(peak=additional)
        self.observed_peak_bytes = max(self.observed_peak_bytes, self.current["charged_bytes"])
        if self.current["projected_peak_bytes"] > self.admission["projected_peak_bytes"]:
            raise CapacityExceeded("V5_PEAK_RESERVATION_EXCEEDED", self.current)
        if self.current["volume_free_bytes"] < additional:
            raise CapacityExceeded("V5_VOLUME_FREE_SPACE_INSUFFICIENT", self.current)
