"""Publish a single verified online SQLite backup without touching the previous one."""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path

from ..database.storage_ledger import backup_coverage, schema_fingerprint
from .storage_foundation import (
    StorageError, copy_database_pages, database_identity, read_database, sha256_file,
)

FORMAT = "ACTION_SQLITE_BACKUP_V1"
BACKUP_ID = re.compile(r"[0-9]{8}_[a-f0-9]{32}")


def _json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise StorageError("BACKUP_MANIFEST_UNREADABLE") from exc
    if not isinstance(value, dict):
        raise StorageError("BACKUP_MANIFEST_INVALID")
    return value


def _sync_directory(path: Path) -> None:
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _publish_json(path: Path, value: dict) -> None:
    temporary = path.with_name(f".p-{uuid.uuid4().hex[:16]}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(value, stream, sort_keys=True, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        _sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def _exclusive_lock(path: Path):
    # The OS releases the byte/range lock after process termination. The
    # lock file itself is never unlinked while another process could open it.
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt

            if path.stat().st_size == 0:
                stream.write(b"\0")
                stream.flush()
            stream.seek(0)
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise StorageError("BACKUP_ALREADY_RUNNING") from exc
        else:
            import fcntl

            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise StorageError("BACKUP_ALREADY_RUNNING") from exc
        yield


class BackupVerifier:
    @staticmethod
    def identity(db: sqlite3.Connection) -> dict:
        identity = database_identity(db)
        metadata = identity["metadata"]
        if (metadata.get("schema_family") != "ACTION_SQLITE_DATA" or
                metadata.get("schema_version") != "2.0.0" or
                metadata.get("database_role") != "PRIMARY" or
                not metadata.get("database_id") or not identity["commit_id"]):
            raise StorageError("BACKUP_PRIMARY_IDENTITY_INVALID")
        return {"database_id": metadata["database_id"], "schema_hash": schema_fingerprint(db),
                "latest_commit_id": identity["commit_id"]}

    def inspect(self, path: Path, *, checks: bool = True, immutable: bool = True) -> dict:
        with read_database(path, immutable=immutable) as db:
            identity = self.identity(db)
            if checks:
                if [row[0] for row in db.execute("PRAGMA integrity_check")] != ["ok"]:
                    raise StorageError("BACKUP_INTEGRITY_FAILED")
                if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise StorageError("BACKUP_FOREIGN_KEYS_FAILED")
            return {**identity, **backup_coverage(db, identity["latest_commit_id"])}


class BackupManager:
    def __init__(self, source: Path, root: Path, *, keep: int = 1,
                 max_seconds: float = 900, reserve_bytes: int = 64 * 1024**2,
                 companion_publisher=None):
        if keep not in (1, 2) or max_seconds <= 0 or reserve_bytes < 0:
            raise ValueError("Invalid backup limits")
        self.source = Path(source).resolve()
        self.root = Path(root).resolve()
        if self.source.is_relative_to(self.root):
            raise StorageError("BACKUP_ROOT_CONTAINS_SOURCE")
        self.keep = keep
        self.max_seconds = max_seconds
        self.reserve_bytes = reserve_bytes
        self.verifier = BackupVerifier()
        self.companion_publisher = companion_publisher
        self.current_path = self.root / "manifests" / "current.json"
        self.pending_path = self.root / "manifests" / "pending.json"

    def _paths(self, backup_id: str) -> tuple[Path, Path, Path]:
        if not isinstance(backup_id, str) or not BACKUP_ID.fullmatch(backup_id):
            raise StorageError("BACKUP_ID_INVALID")
        return (self.root / "staging" / f"action_{backup_id}.tmp",
                self.root / "backups" / f"action_{backup_id}.sqlite3",
                self.root / "manifests" / f"{backup_id}.json")

    def _prepare(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        device = self.root.stat().st_dev
        for key in ("staging", "backups", "manifests", "locks"):
            path = self.root / key
            path.mkdir(exist_ok=True)
            if path.resolve() != path or path.stat().st_dev != device:
                raise StorageError("BACKUP_PATH_NOT_ON_MANAGED_VOLUME")

    def _current(self) -> list[str]:
        if not self.current_path.exists():
            if not self.pending_path.exists() and any(
                    (self.root / "backups").glob("action_*.sqlite3")):
                raise StorageError("BACKUP_POINTER_MISSING")
            return []
        pointer = _json(self.current_path)
        ids = pointer.get("retained")
        if (pointer.get("format") != FORMAT or not isinstance(ids, list) or
                not 1 <= len(ids) <= 2 or any(not isinstance(i, str) for i in ids) or
                len(set(ids)) != len(ids) or pointer.get("backup_id") != ids[0]):
            raise StorageError("BACKUP_POINTER_INVALID")
        for backup_id in ids:
            self._paths(backup_id)
        return ids

    def verify(self, backup_id: str) -> dict:
        _, backup, manifest_path = self._paths(backup_id)
        manifest = _json(manifest_path)
        if (manifest.get("format") != FORMAT or manifest.get("status") != "VERIFIED" or
                manifest.get("backup_id") != backup_id or not backup.is_file() or
                backup.resolve() != backup or backup.stat().st_size != manifest.get("file_size") or
                sha256_file(backup) != manifest.get("file_sha256")):
            raise StorageError("BACKUP_VERIFICATION_FAILED")
        identity = self.verifier.inspect(backup, checks=False)
        if any(manifest.get(key) != value for key, value in identity.items()):
            raise StorageError("BACKUP_MANIFEST_IDENTITY_MISMATCH")
        return manifest

    def _reconcile(self, ids: list[str], *, verified_id: str | None = None) -> None:
        if not self.pending_path.exists():
            return
        pending = _json(self.pending_path)
        backup_id = pending.get("backup_id")
        temp, backup, manifest = self._paths(backup_id)
        if pending.get("format") != FORMAT:
            raise StorageError("BACKUP_PENDING_INVALID")
        previous = pending.get("previous")
        if not isinstance(previous, list) or len(previous) > 2:
            raise StorageError("BACKUP_PENDING_INVALID")
        for old in previous:
            self._paths(old)
        if ids and ids[0] == backup_id:
            if verified_id != backup_id:
                self.verify(backup_id)
            for old in previous:
                if old == backup_id:
                    raise StorageError("BACKUP_PENDING_INVALID")
                if old not in ids:
                    _, old_file, _ = self._paths(old)
                    old_file.unlink(missing_ok=True)
            _sync_directory(backup.parent)
        elif ids == previous:
            backup.unlink(missing_ok=True)
            manifest.unlink(missing_ok=True)
        else:
            raise StorageError("BACKUP_POINTER_PENDING_MISMATCH")
        for suffix in ("", "-journal", "-wal", "-shm"):
            Path(str(temp) + suffix).unlink(missing_ok=True)
        self.pending_path.unlink()
        _sync_directory(self.pending_path.parent)

    def reconcile(self) -> None:
        self._prepare()
        with _exclusive_lock(self.root / "locks" / "backup.lock"):
            self._reconcile(self._current())

    def run(self, business_date: date, *, force_reason: str | None = None) -> dict:
        if force_reason is not None and not force_reason.strip():
            raise ValueError("A reason is required for a forced backup")
        self._prepare()
        with _exclusive_lock(self.root / "locks" / "backup.lock"):
            ids = self._current()
            self._reconcile(ids)
            day = business_date.isoformat()
            if ids:
                current = self.verify(ids[0])
                with read_database(self.source) as source:
                    identity = self.verifier.identity(source)
                if current["database_id"] != identity["database_id"]:
                    raise StorageError("BACKUP_SOURCE_DATABASE_CHANGED")
                if day < current["business_date"]:
                    raise StorageError("BACKUP_DATE_BEFORE_CURRENT")
                if current["business_date"] == day and force_reason is None:
                    if current["schema_hash"] != identity["schema_hash"]:
                        raise StorageError("BACKUP_SCHEMA_CHANGE_REQUIRES_EXPLICIT_RUN")
                    if self.companion_publisher is not None:
                        self.companion_publisher(current)
                    return {**current, "reused": True}
            return self._create(day, ids, force_reason)

    def _create(self, day: str, ids: list[str], reason: str | None) -> dict:
        wal = Path(str(self.source) + "-wal")
        try:
            required = self.source.stat().st_size + wal.stat().st_size
        except FileNotFoundError:
            required = self.source.stat().st_size
        if shutil.disk_usage(self.root).free < required + self.reserve_bytes:
            raise StorageError("BACKUP_DISK_BUDGET_EXCEEDED")
        backup_id = day.replace("-", "") + "_" + uuid.uuid4().hex
        temp, backup, manifest_path = self._paths(backup_id)
        _publish_json(self.pending_path, {"format": FORMAT, "backup_id": backup_id,
                                         "previous": ids})
        with temp.open("xb"):
            pass
        current = _json(self._paths(ids[0])[2]) if ids else None
        with read_database(self.source) as source:
            before = self.verifier.identity(source)
            if current is not None:
                if current.get("database_id") != before["database_id"]:
                    raise StorageError("BACKUP_SOURCE_DATABASE_CHANGED")
            copy_database_pages(source, temp, max_seconds=self.max_seconds)
        identity = self.verifier.inspect(temp)
        if any(identity[key] != before[key] for key in ("database_id", "schema_hash")):
            raise StorageError("BACKUP_SOURCE_IDENTITY_CHANGED")
        if current is not None and (
                any(identity["covered_batches"].get(batch_id) != payload_hash
                    for batch_id, payload_hash in current["covered_batches"].items()) or
                (identity["commit_sequence"] == current["commit_sequence"] and
                 (identity["latest_commit_id"], identity["batch_ledger_hash"]) !=
                 (current["latest_commit_id"], current["batch_ledger_hash"]))):
            raise StorageError("BACKUP_SNAPSHOT_COVERAGE_REGRESSION")
        manifest = {"format": FORMAT, "backup_id": backup_id, "business_date": day,
                    "created_at_utc": datetime.now(timezone.utc).isoformat(),
                    "force_reason": reason, "status": "VERIFIED",
                    "file_size": temp.stat().st_size, "file_sha256": sha256_file(temp),
                    "integrity_check": "PASS", "foreign_key_check": "PASS", **identity}
        with temp.open("r+b") as stream:
            os.fsync(stream.fileno())
        os.replace(temp, backup)
        _sync_directory(backup.parent)
        _publish_json(manifest_path, manifest)
        self.verify(backup_id)
        if self.companion_publisher is not None:
            self.companion_publisher(manifest)
        retained = [backup_id, *ids][:self.keep]
        _publish_json(self.current_path, {"format": FORMAT, "backup_id": backup_id,
                                          "retained": retained})
        if self._current() != retained:
            raise StorageError("BACKUP_POINTER_PUBLICATION_FAILED")
        self._reconcile(retained, verified_id=backup_id)
        return manifest
