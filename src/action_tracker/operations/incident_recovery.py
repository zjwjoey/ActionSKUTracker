"""Prepare and certify an isolated candidate for a localization incident."""
from __future__ import annotations

import tempfile
import uuid
from datetime import date
from pathlib import Path

from ..database.production import repair_primary_localization_regression
from .backup_manager import BackupManager, _publish_json
from .backup_restore import BackupRestoreManager, critical_fingerprints
from .batch_staging import BatchStagingManager
from .recovery_projections import rebuild_recovery_projections
from .storage_foundation import StorageError, read_database


def prepare_localization_incident(restore: BackupRestoreManager, *, name: str,
                                  expected_head: str, affected_run: str,
                                  trusted_snapshot: Path, reason: str) -> dict:
    if not expected_head or not affected_run or not reason.strip():
        raise StorageError("INCIDENT_APPROVAL_SCOPE_REQUIRED")
    manager = restore.manager
    target = restore._target(name)
    receipt_path = target.with_suffix(".incident.json")
    if receipt_path.exists() or receipt_path.is_symlink():
        raise StorageError("INCIDENT_RECEIPT_ALREADY_EXISTS")
    with read_database(manager.source) as db:
        source_before = manager.verifier.identity(db)
    preview = restore.preview(name)
    if preview["latest_commit_id"] != expected_head or source_before["latest_commit_id"] != expected_head:
        raise StorageError("INCIDENT_REQUIRES_FRESH_BACKUP_OF_CURRENT_HEAD")

    baseline = restore.restore(name, backup_id=preview["backup_id"])
    candidate = Path(baseline["target"])
    key = uuid.uuid4().hex
    isolated_archive = manager.root / "incidents" / key[:16]
    isolated_archive.mkdir(parents=True, exist_ok=False)
    staging = BatchStagingManager(isolated_archive / "batches")
    result = repair_primary_localization_regression(
        candidate, trusted_snapshot=trusted_snapshot.resolve(strict=True), run_id=affected_run,
        staging=staging, expected_head=expected_head, incident_batch_id=f"incident-{key}",
        operator_reason=reason,
    )
    expected_commit = result["commit_id"]
    batch = staging.read(f"incident-{key}")
    if batch.read_receipt() is None:
        staging.reconcile_receipts(candidate)
    receipt = batch.read_receipt()
    if receipt is None or receipt["commit_id"] != expected_commit:
        raise StorageError("INCIDENT_COMMIT_RECEIPT_REQUIRED")
    after = critical_fingerprints(candidate, immutable=False)
    unchanged = ("products", "observations", "price_history")
    if any(after.get(table) != baseline["critical_fingerprints"].get(table) for table in unchanged):
        raise StorageError("INCIDENT_CHANGED_PROTECTED_BUSINESS_FACTS")

    projections = rebuild_recovery_projections(candidate, expected_commit)
    candidate_manager = BackupManager(candidate, isolated_archive,
                                      max_seconds=manager.max_seconds, reserve_bytes=manager.reserve_bytes)
    sealed = candidate_manager.run(date.today())
    with tempfile.TemporaryDirectory(prefix=".incident-check-", dir=restore.root) as scratch:
        independent = BackupRestoreManager(candidate_manager, Path(scratch)).restore("check.sqlite3")
    if independent["latest_commit_id"] != expected_commit or independent["critical_fingerprints"] != after:
        raise StorageError("INCIDENT_INDEPENDENT_RESTORE_MISMATCH")
    with read_database(manager.source) as db:
        if manager.verifier.identity(db) != source_before:
            raise StorageError("INCIDENT_PRIMARY_ADVANCED_DURING_PREPARATION")

    report = {"status": "CANDIDATE_VERIFIED_REQUIRES_PROMOTION_APPROVAL",
              "candidate": str(candidate), "incident": result, "projection": projections,
              "independent_archive": str(isolated_archive), "backup_id": sealed["backup_id"],
              "database_id": sealed["database_id"], "old_commit": expected_head, "new_commit": expected_commit,
              "candidate_independent_sha256": independent["backup_sha256"], "production_modified": False}
    _publish_json(receipt_path, report)
    return report
