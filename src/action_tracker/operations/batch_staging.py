"""Store approved input before a transaction and prove which copy covers it."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import os
import shutil
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

from ..database.storage_ledger import LEDGER_COLUMNS, existing_batch, record_storage_commit, schema_fingerprint
from .backup_manager import BackupManager, _exclusive_lock, _json, _publish_json, _sync_directory
from .storage_foundation import StorageError, read_database, sha256_file


log = logging.getLogger(__name__)
COMMIT_RECEIPT = "ACTION_BATCH_COMMIT_RECEIPT_V1"
_ATTACHMENT = re.compile(r"attachment-[a-f0-9]{24}")


def attachment_filename(digest: str) -> str:
    if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise StorageError("STORAGE_ATTACHMENT_DIGEST_INVALID")
    # Keep staging within Windows path limits. The manifest still stores and
    # verifies the complete SHA-256, and exclusive creation rejects collisions.
    return f"attachment-{digest[:24]}"


def staging_from_config(config: Mapping, database: Path) -> BatchStagingManager | None:
    policy = config.get("sqlite_backup_v1") or {}
    enabled = policy.get("enabled", False)
    if enabled is False:
        return None
    if enabled is not True or not policy.get("archive_root") or not policy.get("source_db"):
        raise StorageError("STORAGE_V1_CONFIG_INVALID")
    root = Path(policy["archive_root"])
    source = Path(policy["source_db"])
    if not source.is_absolute() or source.resolve() != Path(database).resolve():
        raise StorageError("STORAGE_V1_SOURCE_PATH_MISMATCH")
    if not root.is_absolute() or source.resolve().is_relative_to(root.resolve()):
        raise StorageError("STORAGE_V1_ARCHIVE_ROOT_INVALID")
    return BatchStagingManager(root.resolve() / "batches",
                               max_bytes=policy.get("max_batch_staging_bytes"))


def managed_recovery_receipt(config: Mapping, database: Path) -> dict | None:
    policy = config.get("sqlite_backup_v1") or {}
    exact = policy.get("exact_daily_replay", False)
    if type(exact) is not bool:
        raise StorageError("EXACT_DAILY_REPLAY_POLICY_INVALID")
    staging = staging_from_config(config, database)
    if staging is None:
        if exact:
            raise StorageError("EXACT_DAILY_REPLAY_REQUIRES_MANAGED_BACKUP")
        if Path(database).is_file():
            with read_database(database) as db:
                if db.execute("SELECT 1 FROM sqlite_schema WHERE name='schema_metadata' AND type='table'").fetchone():
                    require_managed_staging(db, None)
        return None
    if type(policy.get("preserve_projection_materials", False)) is not bool:
        raise StorageError("PROJECTION_POLICY_INVALID")
    manager = BackupManager(database, staging.root.parent)
    with _exclusive_lock(manager.root / "locks" / "backup.lock"):
        ids = manager._current()
        if not ids:
            raise StorageError("STORAGE_NO_CURRENT_BACKUP")
        receipt = manager.verify(ids[0])
        if config["sqlite_backup_v1"].get("preserve_projection_materials") is True:
            from .projection_companion import ProjectionCompanion
            paths = config.get("paths", {})
            if not all(paths.get(key) for key in ("master", "state")):
                raise StorageError("PROJECTION_PATHS_REQUIRED")
            state = Path(paths["state"])
            ProjectionCompanion(database, staging.root.parent,
                {"master": Path(paths["master"]), "known": state / "known_skus.csv",
                 "offline": state / "offline_skus.csv"}).verify(receipt)
        with read_database(database) as primary:
            identity = manager.verifier.identity(primary)
        if (identity["database_id"], identity["schema_hash"]) != (
                receipt["database_id"], receipt["schema_hash"]):
            raise StorageError("STORAGE_CURRENT_BACKUP_IDENTITY_MISMATCH")
        age = datetime.now(timezone.utc) - datetime.fromisoformat(receipt["created_at_utc"])
        max_lag = config["sqlite_backup_v1"].get("max_backup_age_hours", 48)
        if (type(max_lag) is not int or max_lag < 1 or
                not 0 <= age.total_seconds() <= 3600 * max_lag):
            raise StorageError("STORAGE_CURRENT_BACKUP_TOO_OLD")
        return {"policy": "SHARED_SQLITE_BACKUP_V1", "backup_id": receipt["backup_id"],
                "latest_commit_id": receipt["latest_commit_id"]}


def require_managed_staging(db: sqlite3.Connection, staging: BatchStagingManager | None) -> None:
    initialized = db.execute(
        "SELECT 1 FROM schema_metadata WHERE key='storage_ledger_baseline'"
    ).fetchone() is not None
    if initialized and staging is None:
        raise StorageError("STORAGE_V1_STAGING_REQUIRED")
    if staging is not None and not initialized:
        raise StorageError("STORAGE_V1_MIGRATION_REQUIRED")
    if staging is not None:
        db.execute("PRAGMA cache_size=-16384")


@dataclass(frozen=True)
class PreparedBatch:
    batch_id: str
    payload_hash: str
    source_type: str
    base_commit_id: str
    evidence_hash: str
    created_at_utc: str
    directory: Path

    def existing_commit(self, db: sqlite3.Connection) -> str | None:
        return existing_batch(db, self.batch_id, self.payload_hash)

    def record(self, db: sqlite3.Connection, *, commit_id: str, schema_hash: str) -> int:
        return record_storage_commit(
            db, batch_id=self.batch_id, payload_hash=self.payload_hash,
            source_type=self.source_type, base_commit_id=self.base_commit_id,
            commit_id=commit_id, schema_hash=schema_hash, evidence_hash=self.evidence_hash,
            replayability="APPROVED_PAYLOAD_V1",
        )


    def _check_receipt(self, receipt: dict) -> None:
        expected = {"format": COMMIT_RECEIPT, "batch_id": self.batch_id,
                    "payload_hash": self.payload_hash, "source_type": self.source_type,
                    "base_commit_id": self.base_commit_id, "evidence_hash": self.evidence_hash}
        if (any(receipt.get(key) != value for key, value in expected.items()) or
                type(receipt.get("commit_sequence")) is not int or receipt["commit_sequence"] < 1 or
                any(not isinstance(receipt.get(key), str) or not receipt[key] for key in
                    ("database_id", "commit_id", "committed_at", "schema_hash", "replayability"))):
            raise StorageError("STORAGE_COMMIT_RECEIPT_MISMATCH")

    def read_receipt(self) -> dict | None:
        path = self.directory / "committed.json"
        if path.resolve() != path:
            raise StorageError("STORAGE_COMMIT_RECEIPT_UNSAFE")
        if not path.exists():
            return None
        receipt = _json(path)
        self._check_receipt(receipt)
        return receipt

    def write_receipt(self, db: sqlite3.Connection, *, commit_id: str) -> dict:
        """Publish proof only after the caller's SQL transaction is committed."""
        if db.in_transaction:
            raise StorageError("STORAGE_COMMIT_RECEIPT_REQUIRES_COMMITTED_TRANSACTION")
        values = db.execute(
            "SELECT " + ",".join(f"l.{key}" for key in LEDGER_COLUMNS) +
            ",m.value FROM storage_commit_ledger l JOIN commit_batches c USING(commit_id) "
            "JOIN schema_metadata m ON m.key='database_id' "
            "WHERE l.batch_id=? AND c.commit_id=? AND c.status='COMMITTED' "
            "AND c.base_commit_id=l.base_commit_id AND c.committed_at=l.committed_at",
            (self.batch_id, commit_id),
        ).fetchone()
        if values is None:
            raise StorageError("STORAGE_COMMIT_RECEIPT_LEDGER_MISSING")
        receipt = {"format": COMMIT_RECEIPT, **dict(zip((*LEDGER_COLUMNS, "database_id"), values))}
        self._check_receipt(receipt)
        with _exclusive_lock(self.directory / "commit.lock"):
            old = self.read_receipt()
            if old is None:
                _publish_json(self.directory / "committed.json", receipt)
            elif old != receipt:
                raise StorageError("STORAGE_COMMIT_RECEIPT_CONFLICT")
        return receipt


def commit_staged_transaction(db: sqlite3.Connection, batch: PreparedBatch | None, commit_id: str) -> None:
    if batch is not None:
        batch.record(db, commit_id=commit_id, schema_hash=schema_fingerprint(db))
    db.commit()
    if batch is not None:
        try:
            batch.write_receipt(db, commit_id=commit_id)
        except (OSError, sqlite3.Error, StorageError):
            # The business transaction succeeded. Keep its approved package and
            # reconcile from the live ledger instead of telling a caller to retry it.
            log.exception("Committed batch receipt pending reconciliation: %s", batch.batch_id)


class BatchStagingManager:
    def __init__(self, root: Path, *, max_bytes: int | None = None):
        self.root = Path(root).resolve()
        if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 1):
            raise StorageError("STORAGE_STAGE_BUDGET_INVALID")
        self.max_bytes = max_bytes

    def disk_usage(self) -> int:
        """Size all managed stage files, including interrupted publications."""
        if not self.root.exists():
            return 0
        used = 0
        for directory in self.root.iterdir():
            if not (re.fullmatch(r"[a-f0-9]{64}", directory.name) or directory.name.startswith(".stage-")):
                continue
            if directory.resolve() != directory or not directory.is_dir():
                raise StorageError("STORAGE_STAGE_DIRECTORY_UNSAFE")
            for path in directory.iterdir():
                if path.resolve() != path or not path.is_file():
                    raise StorageError("STORAGE_STAGED_FILE_UNSAFE")
                used += path.stat().st_size
        return used

    def _directory(self, batch_id: str) -> Path:
        if not isinstance(batch_id, str) or not batch_id or len(batch_id) > 500:
            raise StorageError("STORAGE_BATCH_IDENTITY_INVALID")
        return self.root / hashlib.sha256(batch_id.encode()).hexdigest()

    @staticmethod
    def _files(directory: Path, *, covered_payload_sha256: str | None = None) -> dict[str, str]:
        payload = directory / "payload.json"
        covered = covered_payload_sha256 is not None and not payload.exists() and not payload.is_symlink()
        names = ("qa_evidence.json", "source_manifest.json")
        paths = [directory / name for name in names]
        if not covered:
            paths.append(payload)
        paths.extend(path for path in directory.iterdir() if _ATTACHMENT.fullmatch(path.name))
        if any(path.resolve() != path or not path.is_file() for path in paths):
            raise StorageError("STORAGE_STAGED_FILE_UNSAFE")
        result = {path.name: sha256_file(path) for path in paths}
        if covered:
            result[payload.name] = covered_payload_sha256
        return result

    @staticmethod
    def _evidence(manifest: dict) -> str:
        return hashlib.sha256(json.dumps(manifest, ensure_ascii=False, sort_keys=True)
                              .encode("utf-8")).hexdigest()

    def read(self, batch_id: str, *, covered_payload_sha256: str | None = None) -> PreparedBatch:
        directory = self._directory(batch_id)
        path = directory / "batch_manifest.json"
        if path.resolve() != path:
            raise StorageError("STORAGE_STAGED_FILE_UNSAFE")
        manifest = _json(path)
        if (manifest.get("batch_id") != batch_id or
                manifest.get("format") != "ACTION_APPROVED_BATCH_V1" or
                manifest.get("files") != self._files(directory, covered_payload_sha256=covered_payload_sha256)):
            raise StorageError("STORAGE_STAGED_BATCH_DAMAGED")
        return PreparedBatch(batch_id, manifest["files"]["payload.json"], manifest["source_type"],
                             manifest["base_commit_id"], self._evidence(manifest),
                             manifest["created_at_utc"], directory)

    def stage(self, *, batch_id: str, source_type: str, base_commit_id: str,
              payload: dict, qa_evidence: dict, source_manifest: dict,
              attachments: Mapping[str, Path] | None = None) -> PreparedBatch:
        if not (source_type and base_commit_id and payload and qa_evidence and source_manifest):
            raise StorageError("STORAGE_STAGE_INPUT_INCOMPLETE")
        directory = self._directory(batch_id)
        self.root.mkdir(parents=True, exist_ok=True)
        with _exclusive_lock(self.root / "staging.lock"):
            working = self.root / f".stage-{uuid.uuid4().hex}"
            working.mkdir()
            try:
                _publish_json(working / "payload.json", payload)
                _publish_json(working / "qa_evidence.json", qa_evidence)
                _publish_json(working / "source_manifest.json", source_manifest)
                for digest, source in (attachments or {}).items():
                    destination = working / attachment_filename(digest)
                    with source.open("rb") as input_file, destination.open("xb") as output_file:
                        shutil.copyfileobj(input_file, output_file, length=1024 * 1024)
                        output_file.flush()
                        os.fsync(output_file.fileno())
                files = self._files(working)
                if any(files[attachment_filename(digest)] != digest for digest in (attachments or {})):
                    raise StorageError("STORAGE_ATTACHMENT_HASH_MISMATCH")
                if directory.exists():
                    previous = self.read(batch_id)
                    existing = _json(directory / "batch_manifest.json")
                    if (previous.source_type != source_type or previous.base_commit_id != base_commit_id
                            or existing["files"] != files):
                        raise StorageError("STORAGE_BATCH_PAYLOAD_CONFLICT")
                    return previous
                receipt = {"format": "ACTION_APPROVED_BATCH_V1", "batch_id": batch_id,
                           "source_type": source_type, "base_commit_id": base_commit_id,
                           "files": files, "created_at_utc": datetime.now(timezone.utc).isoformat()}
                _publish_json(working / "batch_manifest.json", receipt)
                if self.max_bytes is not None and self.disk_usage() > self.max_bytes:
                    raise StorageError("STORAGE_STAGE_BUDGET_EXCEEDED")
                os.rename(working, directory)
                _sync_directory(self.root)
            finally:
                # Only remove this invocation's unpublished scratch directory.
                if working.exists():
                    shutil.rmtree(working)
            return self.read(batch_id)


    def inventory(self, *, covered_payloads: Mapping[str, str] | None = None):
        if not self.root.is_dir():
            return
        for directory in sorted(self.root.iterdir()):
            if re.fullmatch(r"[a-f0-9]{64}", directory.name):
                manifest = _json(directory / "batch_manifest.json")
                batch_id = manifest.get("batch_id")
                batch = self.read(batch_id, covered_payload_sha256=(covered_payloads or {}).get(batch_id))
                if batch.directory != directory:
                    raise StorageError("STORAGE_STAGED_BATCH_DIRECTORY_MISMATCH")
                yield batch

    def reconcile_receipts(self, primary: Path, *, covered_payloads: Mapping[str, str] | None = None) -> dict:
        confirmed, unconfirmed = [], []
        with read_database(primary) as db:
            for batch in self.inventory(covered_payloads=covered_payloads):
                row = db.execute("SELECT commit_id FROM storage_commit_ledger WHERE batch_id=?",
                                 (batch.batch_id,)).fetchone()
                if row is None:
                    if batch.read_receipt() is not None:
                        raise StorageError("STORAGE_COMMIT_RECEIPT_NOT_IN_PRIMARY")
                    unconfirmed.append(batch.batch_id)
                    continue
                confirmed.append(batch.write_receipt(db, commit_id=row[0])["batch_id"])
        return {"confirmed": confirmed, "unconfirmed": unconfirmed}


class BatchCoverageManager:
    def __init__(self, backups: BackupManager, staging: BatchStagingManager):
        self.backups = backups
        self.staging = staging

    def verify_current(self, batch_id: str) -> dict:
        """Verify recovery coverage only. Source and QA retention are separate."""
        with _exclusive_lock(self.backups.root / "locks" / "backup.lock"):
            return self._verify_batch(self.staging.read(batch_id), all_retained=False)

    def verify_retained(self, batch_id: str) -> dict:
        """A retained rollback point must never lose one of its replay inputs."""
        with self.hold_retained(batch_id) as evidence:
            return evidence

    @contextmanager
    def hold_retained(self, batch_id: str, *, expected_payload_sha256: str | None = None):
        """Keep the verified backup set steady through an evidence-bound operation."""
        if expected_payload_sha256 is not None and (
                not isinstance(expected_payload_sha256, str) or
                not re.fullmatch(r"[a-f0-9]{64}", expected_payload_sha256)):
            raise StorageError("STORAGE_BATCH_PAYLOAD_HASH_INVALID")
        with (_exclusive_lock(self.backups.root / "locks" / "backup.lock"),
              _exclusive_lock(self.staging.root / "staging.lock")):
            if self.backups.pending_path.exists():
                raise StorageError("STORAGE_BACKUP_PENDING_RECONCILIATION")
            batch = self.staging.read(batch_id, covered_payload_sha256=expected_payload_sha256)
            if expected_payload_sha256 is not None and batch.payload_hash != expected_payload_sha256:
                raise StorageError("STORAGE_BATCH_PAYLOAD_HASH_CHANGED")
            yield self._verify_batch(batch, all_retained=True)

    def _verify_batch(self, batch: PreparedBatch, *, all_retained: bool) -> dict:
        batch_id = batch.batch_id
        ids = self.backups._current()
        if not ids:
            raise StorageError("STORAGE_NO_CURRENT_BACKUP")
        query = ("SELECT payload_hash,evidence_hash,commit_id FROM storage_commit_ledger "
                 "WHERE batch_id=?")
        with read_database(self.backups.source) as primary:
            identity = self.backups.verifier.identity(primary)
            row = primary.execute(query, (batch_id,)).fetchone()
        if row is None or tuple(row)[:2] != (batch.payload_hash, batch.evidence_hash):
            raise StorageError("STORAGE_PRIMARY_BATCH_MISMATCH")
        covered = []
        for backup_id in ids if all_retained else ids[:1]:
            receipt = self.backups.verify(backup_id)
            if receipt["covered_batches"].get(batch_id) != batch.payload_hash:
                raise StorageError("STORAGE_BATCH_NOT_BACKED_UP")
            if identity["database_id"] != receipt["database_id"]:
                raise StorageError("STORAGE_BACKUP_DATABASE_MISMATCH")
            with read_database(self.backups._paths(backup_id)[1], immutable=True) as snapshot:
                copied = snapshot.execute(query, (batch_id,)).fetchone()
            if copied is None or tuple(copied) != tuple(row):
                raise StorageError("STORAGE_BACKUP_BATCH_MISMATCH")
            covered.append({"backup_id": backup_id, "file_sha256": receipt["file_sha256"]})
        evidence = {"backup_id": ids[0], "batch_id": batch_id, "payload_hash": batch.payload_hash,
                    "status": "BACKUP_COVERED"}
        if all_retained:
            evidence["commit_id"] = row[2]
            evidence["retained_backups"] = covered
            evidence["payload_path"] = str(batch.directory / "payload.json")
        return evidence
