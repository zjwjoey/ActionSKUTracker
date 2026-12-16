"""Durable scheduler diagnostics outside the backup volume."""
from __future__ import annotations

import errno
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .backup_manager import _json, _publish_json
from .storage_foundation import StorageError


class BackupRunStatus:
    def __init__(self, state_root: Path | None):
        self.root = Path(state_root) / "sqlite_backup_v1" if state_root is not None else None

    def latest(self) -> dict:
        if self.root is None:
            return {"last_success": None, "last_failure": None}
        names = {"last_success": "last-success.json", "last_failure": "last-failure.json"}
        return {key: _json(self.root / name) if (self.root / name).is_file() else None
                for key, name in names.items()}

    def _record(self, filename: str, value: dict) -> None:
        if self.root is None:
            return
        self.root.mkdir(parents=True, exist_ok=True)
        _publish_json(self.root / filename, {**value, "finished_at_utc": datetime.now(timezone.utc).isoformat()})

    def run(self, manager, today, *, force_reason: str | None) -> dict:
        try:
            result = manager.run(today, force_reason=force_reason)
        except (OSError, sqlite3.Error, ValueError, StorageError) as exc:
            status = "FAILED"
            if isinstance(exc, PermissionError):
                status = "PERMISSION_BLOCKED"
            elif isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                status = "CAPACITY_BLOCKED"
            elif str(exc) == "BACKUP_DISK_BUDGET_EXCEEDED":
                status = "CAPACITY_BLOCKED"
            elif isinstance(exc, StorageError) and "VERIFICATION" in str(exc):
                status = "VERIFICATION_FAILED"
            self._record("last-failure.json", {"status": status, "reason": str(exc),
                         "date": today.isoformat(), "archive_root": str(manager.root)})
            raise
        self._record("last-success.json", {"status": "PUBLISHED", "date": today.isoformat(),
                     "backup_id": result["backup_id"], "commit_id": result["latest_commit_id"],
                     "reused": result.get("reused", False)})
        return result
