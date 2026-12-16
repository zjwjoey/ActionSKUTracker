"""Restore a verified SQLite backup to a new isolated file."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import uuid
from pathlib import Path

from .backup_manager import BackupManager, _exclusive_lock, _sync_directory
from .storage_foundation import StorageError, read_database, sha256_file


_CRITICAL = (
    "products", "product_localizations", "localization_fields", "product_fact_versions",
    "observations", "price_history", "event_history", "commit_batches", "storage_commit_ledger",
)


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def critical_fingerprints(path: Path, *, immutable: bool = True) -> dict:
    """Hash each key table in key order with one row in memory."""
    result = {}
    with read_database(path, immutable=immutable) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        for name in _CRITICAL:
            if name not in tables:
                continue
            quoted = _quote(name)
            keys = sorted((int(r[5]), str(r[1])) for r in db.execute(f"PRAGMA table_info({quoted})") if r[5])
            order = ", ".join(_quote(key) for _, key in keys) if keys else "_rowid_"
            rows = db.execute(f"SELECT * FROM {quoted} ORDER BY {order}")
            count = 0
            digest = hashlib.sha256()
            for row in rows:
                values = [({"bytes_hex": item.hex()} if isinstance(item, bytes) else item) for item in row]
                digest.update(json.dumps(values, ensure_ascii=False).encode("utf-8") + b"\n")
                count += 1
            result[name] = {"rows": count, "sha256": digest.hexdigest()}
    return result


class BackupRestoreManager:
    def __init__(self, manager: BackupManager, restore_root: Path):
        self.manager = manager
        self.root = Path(restore_root).resolve()
        if (manager.source.is_relative_to(self.root) or manager.root.is_relative_to(self.root) or
                self.root.is_relative_to(manager.root)):
            raise StorageError("RESTORE_ROOT_OVERLAPS_PRIMARY_OR_ARCHIVE")

    def _target(self, name: str) -> Path:
        if not name or Path(name).name != name or not name.endswith(".sqlite3") or ":" in name:
            raise StorageError("RESTORE_TARGET_NAME_INVALID")
        target = self.root / name
        if target.resolve() != target or target.exists():
            raise StorageError("RESTORE_TARGET_EXISTS")
        for suffix in ("-wal", "-shm", "-journal"):
            if Path(str(target) + suffix).exists():
                raise StorageError("RESTORE_TARGET_SIDECAR_EXISTS")
        return target

    def _selected(self, backup_id: str | None) -> dict:
        retained = self.manager._current()
        if not retained or (backup_id is not None and backup_id not in retained):
            raise StorageError("RESTORE_BACKUP_NOT_RETAINED")
        return self.manager.verify(backup_id or retained[0])

    def preview(self, name: str, *, backup_id: str | None = None) -> dict:
        target = self._target(name)
        with _exclusive_lock(self.manager.root / "locks" / "backup.lock"):
            receipt = self._selected(backup_id)
            return {"status": "READY", "target": str(target), "backup_id": receipt["backup_id"],
                    "minimum_bytes": receipt["file_size"], "database_id": receipt["database_id"],
                    "latest_commit_id": receipt["latest_commit_id"],
                    "commit_sequence": receipt["commit_sequence"]}

    def restore(self, name: str, *, backup_id: str | None = None) -> dict:
        target = self._target(name)
        self.root.mkdir(parents=True, exist_ok=True)
        temporary = self.root / f".restore-{uuid.uuid4().hex}.tmp"
        with _exclusive_lock(self.manager.root / "locks" / "backup.lock"):
            receipt = self._selected(backup_id)
            if shutil.disk_usage(self.root).free < receipt["file_size"] + self.manager.reserve_bytes:
                raise StorageError("RESTORE_DISK_BUDGET_EXCEEDED")
            archive = self.manager._paths(receipt["backup_id"])[1]
            try:
                with archive.open("rb") as source, temporary.open("xb") as destination:
                    shutil.copyfileobj(source, destination, length=1024 * 1024)
                    destination.flush()
                    os.fsync(destination.fileno())
                if sha256_file(temporary) != receipt["file_sha256"]:
                    raise StorageError("RESTORE_BYTES_DIFFER")
                actual = self.manager.verifier.inspect(temporary)
                if any(receipt.get(field) != value for field, value in actual.items()):
                    raise StorageError("RESTORE_MANIFEST_IDENTITY_MISMATCH")
                fingerprints = critical_fingerprints(temporary)
                if fingerprints != critical_fingerprints(archive):
                    raise StorageError("RESTORE_BUSINESS_FINGERPRINT_MISMATCH")
                # Hard-link publication is exclusive across platforms and cannot
                # overwrite an existing target. Both names stay on the restore volume.
                os.link(temporary, target)
                _sync_directory(self.root)
            finally:
                temporary.unlink(missing_ok=True)
        return {"status": "BASELINE_RESTORED", "target": str(target), "backup_id": receipt["backup_id"],
                "database_id": actual["database_id"], "schema_hash": actual["schema_hash"],
                "latest_commit_id": actual["latest_commit_id"], "commit_sequence": actual["commit_sequence"],
                "backup_sha256": receipt["file_sha256"], "integrity_check": "PASS", "foreign_key_check": "PASS",
                "critical_fingerprints": fingerprints}
