"""Capture exact projection files and their acknowledgement for one committed batch."""
from __future__ import annotations

import hashlib
import os
import shutil
import uuid
from pathlib import Path

from ..database.connection import connect
from .backup_manager import _exclusive_lock, _json, _publish_json, _sync_directory
from .batch_staging import PreparedBatch
from .storage_foundation import StorageError, database_identity, projection_audit, read_database, sha256_file


class ProjectionBatchEvidence:
    """Evidence only: it does not alter the database or its live projections."""

    def __init__(self, root: Path):
        self.root = Path(root).resolve()

    def _directory(self, batch_id: str) -> Path:
        if not isinstance(batch_id, str) or not batch_id:
            raise StorageError("PROJECTION_BATCH_ID_INVALID")
        return self.root / hashlib.sha256(batch_id.encode()).hexdigest()

    def capture(self, database: Path, batch: PreparedBatch, projections: dict[str, Path]) -> dict:
        receipt = batch.read_receipt()
        if receipt is None:
            raise StorageError("PROJECTION_BATCH_UNCONFIRMED")
        self.root.mkdir(parents=True, exist_ok=True)
        with _exclusive_lock(self.root / "projection-evidence.lock"):
            final = self._directory(batch.batch_id)
            if final.exists():
                existing = self.verify(batch)
                current = projection_audit(database, projections)
                if (current["status"] != "PASS" or current["identity"]["commit_id"] != receipt["commit_id"] or
                    current["identity"]["metadata"].get("database_id") != receipt["database_id"] or
                    current["export_sync"] != existing["export_sync"]):
                    raise StorageError("PROJECTION_BATCH_EVIDENCE_CONFLICT")
                return existing
            audit = projection_audit(database, projections)
            if (audit["status"] != "PASS" or audit["identity"]["commit_id"] != receipt["commit_id"] or
                audit["identity"]["metadata"].get("database_id") != receipt["database_id"]):
                raise StorageError("PROJECTION_BATCH_NOT_SYNCED")
            with read_database(database) as db:
                ledger = db.execute("SELECT payload_hash,evidence_hash,commit_id FROM storage_commit_ledger WHERE batch_id=?",
                                    (batch.batch_id,)).fetchone()
            if tuple(ledger or ()) != (batch.payload_hash, batch.evidence_hash, receipt["commit_id"]):
                raise StorageError("PROJECTION_BATCH_LEDGER_MISMATCH")
            temporary = self.root / (".projection-batch-" + uuid.uuid4().hex)
            temporary.mkdir()
            try:
                files = {}
                for key in ("master", "known", "offline"):
                    source = Path(projections[key])
                    target = temporary / (key + source.suffix)
                    with source.open("rb") as inp, target.open("xb") as out:
                        shutil.copyfileobj(inp, out, 1024 * 1024)
                        out.flush()
                        os.fsync(out.fileno())
                    digest = sha256_file(target)
                    if digest != audit["projections"][key]["expected"]:
                        raise StorageError("PROJECTION_BATCH_COPY_MISMATCH")
                    files[key] = {"name": target.name, "sha256": digest, "size": target.stat().st_size}
                final_audit = projection_audit(database, projections)
                if (final_audit["status"] != "PASS" or final_audit["identity"] != audit["identity"] or
                    final_audit["export_sync"] != audit["export_sync"]):
                    raise StorageError("PROJECTION_BATCH_SOURCE_CHANGED")
                manifest = {"format": "ACTION_PROJECTION_BATCH_EVIDENCE_V1", "receipt": receipt,
                            "export_sync": audit["export_sync"], "files": files}
                _publish_json(temporary / "manifest.json", manifest)
                os.rename(temporary, final)
                _sync_directory(self.root)
            finally:
                if temporary.exists() and temporary.parent == self.root:
                    shutil.rmtree(temporary)
            return self.verify(batch)

    def verify(self, batch: PreparedBatch) -> dict:
        directory = self._directory(batch.batch_id)
        if directory.resolve() != directory or not directory.is_dir():
            raise StorageError("PROJECTION_BATCH_EVIDENCE_MISSING")
        try:
            manifest = _json(directory / "manifest.json")
            receipt = batch.read_receipt()
            if (receipt is None or manifest["format"] != "ACTION_PROJECTION_BATCH_EVIDENCE_V1" or
                manifest["receipt"] != receipt or set(manifest["files"]) != {"master", "known", "offline"} or
                manifest["export_sync"]["commit_id"] != receipt["commit_id"] or
                manifest["export_sync"]["status"] != "SUCCESS"):
                raise ValueError("identity")
            for key, entry in manifest["files"].items():
                name = entry["name"]
                if Path(name).name != name or not name.startswith(key + "."):
                    raise ValueError("path")
                file = directory / name
                if (file.resolve() != file or not file.is_file() or file.stat().st_size != entry["size"] or
                    sha256_file(file) != entry["sha256"] or
                    entry["sha256"] != manifest["export_sync"][key + "_sha256"] or
                    manifest["export_sync"][key + "_status"] != "SUCCESS"):
                    raise ValueError("file")
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise StorageError("PROJECTION_BATCH_EVIDENCE_INVALID") from exc
        return manifest

    def restore_isolated(self, batch: PreparedBatch, *, target: Path, primary: Path,
                         restore_root: Path) -> dict:
        """Restore exact files and acknowledgment only into an isolated candidate."""
        root = Path(restore_root).resolve()
        target = Path(target).resolve()
        primary = Path(primary).resolve()
        if (not root.is_dir() or not target.is_file() or not target.is_relative_to(root) or target == primary or
            (primary.exists() and os.path.samefile(target, primary))):
            raise StorageError("PROJECTION_RESTORE_TARGET_UNSAFE")
        evidence = self.verify(batch)
        receipt = evidence["receipt"]
        expected = evidence["export_sync"]
        columns = ("commit_id", "master_status", "known_status", "offline_status", "master_sha256",
                   "known_sha256", "offline_sha256", "last_attempt_at", "error", "status")
        if set(expected) != set(columns):
            raise StorageError("PROJECTION_BATCH_ACK_SCHEMA_MISMATCH")
        suffix = hashlib.sha256(batch.batch_id.encode()).hexdigest()[:12]
        final = root / (target.stem + ".original-projections-" + suffix)
        if final.exists() or final.is_symlink():
            raise StorageError("PROJECTION_RESTORE_TARGET_EXISTS")
        temporary = root / (".restore-projections-" + uuid.uuid4().hex)
        temporary.mkdir()
        try:
            for entry in evidence["files"].values():
                source = self._directory(batch.batch_id) / entry["name"]
                destination = temporary / entry["name"]
                with source.open("rb") as inp, destination.open("xb") as out:
                    shutil.copyfileobj(inp, out, 1024 * 1024)
                    out.flush()
                    os.fsync(out.fileno())
                if sha256_file(destination) != entry["sha256"]:
                    raise StorageError("PROJECTION_RESTORE_COPY_MISMATCH")
            if self.verify(batch) != evidence:
                raise StorageError("PROJECTION_BATCH_SOURCE_CHANGED")
            os.rename(temporary, final)
            _sync_directory(root)
            with connect(target) as db:
                db.execute("BEGIN IMMEDIATE")
                identity = database_identity(db)
                ledger = db.execute("SELECT payload_hash,evidence_hash,commit_id FROM storage_commit_ledger WHERE batch_id=?",
                                    (batch.batch_id,)).fetchone()
                if (identity["commit_id"] != receipt["commit_id"] or
                    identity["metadata"].get("database_id") != receipt["database_id"] or
                    tuple(ledger or ()) != (batch.payload_hash, batch.evidence_hash, receipt["commit_id"])):
                    raise StorageError("PROJECTION_RESTORE_IDENTITY_MISMATCH")
                row = db.execute("SELECT * FROM export_sync WHERE commit_id=?", (receipt["commit_id"],)).fetchone()
                pending = {"commit_id": receipt["commit_id"], "master_status": "PENDING", "known_status": "PENDING",
                           "offline_status": "PENDING", "master_sha256": None, "known_sha256": None,
                           "offline_sha256": None, "last_attempt_at": None, "error": None, "status": "PENDING"}
                if row is None or dict(row) != pending:
                    raise StorageError("PROJECTION_RESTORE_ACK_NOT_PENDING")
                db.execute("UPDATE export_sync SET master_status=?,known_status=?,offline_status=?,master_sha256=?,"
                           "known_sha256=?,offline_sha256=?,last_attempt_at=?,error=?,status=? WHERE commit_id=?",
                           tuple(expected[key] for key in columns[1:]) + (receipt["commit_id"],))
                if self.verify(batch) != evidence:
                    raise StorageError("PROJECTION_BATCH_SOURCE_CHANGED")
                if dict(db.execute("SELECT * FROM export_sync WHERE commit_id=?", (receipt["commit_id"],)).fetchone()) != expected:
                    raise StorageError("PROJECTION_RESTORE_ACK_MISMATCH")
        except Exception:
            if final.is_dir() and final.parent == root:
                shutil.rmtree(final)
            raise
        finally:
            if temporary.is_dir() and temporary.parent == root:
                shutil.rmtree(temporary)
        return {"status": "ISOLATED_PROJECTION_EVIDENCE_RESTORED", "commit_id": receipt["commit_id"],
                "output_dir": str(final), "files": evidence["files"]}

    def release_covered(self, backups, staging, batch_id: str) -> dict:
        """Release only our copied projections after every retained backup covers them."""
        from .batch_staging import BatchCoverageManager
        from .projection_companion import ProjectionCompanion
        directory = self._directory(batch_id)
        if directory.resolve() != directory or not directory.is_dir():
            raise StorageError("PROJECTION_BATCH_EVIDENCE_MISSING")
        with BatchCoverageManager(backups, staging).hold_retained(batch_id) as coverage:
            with _exclusive_lock(self.root / "projection-evidence.lock"):
                batch = staging.read(batch_id)
                manifest_path = directory / "manifest.json"
                manifest = _json(manifest_path)
                marker_path = directory / "release.json"
                receipt = batch.read_receipt()
                if marker_path.exists():
                    marker = _json(marker_path)
                    if (marker.get("format") != "ACTION_PROJECTION_RELEASE_V1" or
                        marker.get("receipt") != receipt or marker.get("manifest_sha256") != sha256_file(manifest_path)):
                        raise StorageError("PROJECTION_RELEASE_RECEIPT_MISMATCH")
                else:
                    self.verify(batch)
                    marker = {"format": "ACTION_PROJECTION_RELEASE_V1", "receipt": receipt,
                              "manifest_sha256": sha256_file(manifest_path), "removed": []}
                for item in coverage["retained_backups"]:
                    backup = backups.verify(item["backup_id"])
                    ProjectionCompanion(backups.source, backups.root, {}).verify(backup)
                    with read_database(backups._paths(item["backup_id"])[1], immutable=True) as db:
                        row = db.execute("SELECT * FROM export_sync WHERE commit_id=?", (receipt["commit_id"],)).fetchone()
                    if row is None or dict(row) != manifest["export_sync"]:
                        raise StorageError("PROJECTION_RELEASE_NOT_COVERED")
                marker["retained_backups"] = coverage["retained_backups"]
                _publish_json(marker_path, marker)
                for key, entry in manifest["files"].items():
                    file = directory / entry["name"]
                    if file.resolve() != file or Path(entry["name"]).name != entry["name"]:
                        raise StorageError("PROJECTION_RELEASE_PATH_UNSAFE")
                    if file.exists():
                        if not file.is_file() or sha256_file(file) != entry["sha256"]:
                            raise StorageError("PROJECTION_RELEASE_FILE_CHANGED")
                        file.unlink()
                        _sync_directory(directory)
                    if key not in marker["removed"]:
                        marker["removed"].append(key)
                        _publish_json(marker_path, marker)
                return {**marker, "status": "PROJECTION_BATCH_COVERED_RELEASED"}
