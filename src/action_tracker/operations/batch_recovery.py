"""Plan and replay independently confirmed batches on a restored SQLite candidate."""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from ..database.connection import connect
from ..database.immutable_patches import _TRANSITIONS
from ..database.price_correction import apply_verified_original_price_absence
from ..database.production import (
    CommitBundle, ProductionWriter, apply_approved_localization_patches, apply_detail_corrections,
    repair_primary_localization_regression,
)
from ..database.provenance_closure import (
    apply_metadata_only_closures, apply_source_absence_closures, rebind_current_localization_aggregate_hashes,
)
from ..localization.delegated_approval import validate_delegation
from .backup_manager import _exclusive_lock, _json
from .backup_restore import BackupRestoreManager, critical_fingerprints
from .batch_staging import BatchStagingManager, attachment_filename
from .recovery_projections import rebuild_recovery_projections
from .recovery_registry import restore_delegated_registry, restore_exact_row
from .storage_foundation import StorageError, read_database


_APPLIERS = {
    "DETAIL_CORRECTION": apply_detail_corrections,
    "LOCALIZATION_REGRESSION_REPAIR": repair_primary_localization_regression,
    "LOCALIZATION_PATCH_APPLY": apply_approved_localization_patches,
    "VERIFIED_ORIGINAL_PRICE_CLEAR": apply_verified_original_price_absence,
    "AGGREGATE_LOCALIZATION_METADATA_REBIND": rebind_current_localization_aggregate_hashes,
    "SOURCE_ABSENCE_METADATA_CLOSURE": apply_source_absence_closures,
    "REGISTRY_METADATA_CLOSURE": apply_metadata_only_closures,
}


class BatchRecovery:
    def __init__(self, restore: BackupRestoreManager, staging: BatchStagingManager):
        self.restore = restore
        self.staging = staging

    def plan(self, *, backup_id: str | None = None) -> dict:
        manager = self.restore.manager
        with _exclusive_lock(manager.root / "locks" / "backup.lock"):
            snapshot = self.restore._selected(backup_id)
            archived = manager._paths(snapshot["backup_id"])[1]
            return self._plan(snapshot, archived)

    def _plan(self, snapshot: dict, archived: Path) -> dict:
        covered = snapshot["covered_batches"]
        confirmed, unresolved = [], []
        with read_database(archived, immutable=True) as db:
            for batch in self.staging.inventory(covered_payloads=covered):
                if batch.batch_id in covered:
                    row = db.execute(
                        "SELECT payload_hash,evidence_hash FROM storage_commit_ledger WHERE batch_id=?",
                        (batch.batch_id,),
                    ).fetchone()
                    if tuple(row or ()) != (batch.payload_hash, batch.evidence_hash):
                        raise StorageError("RECOVERY_COVERED_BATCH_CONFLICT")
                    continue
                receipt = batch.read_receipt()
                if receipt is None:
                    unresolved.append({"batch_id": batch.batch_id, "reason": "COMMIT_UNCONFIRMED"})
                    continue
                if receipt["database_id"] != snapshot["database_id"]:
                    raise StorageError("RECOVERY_COMMIT_DATABASE_MISMATCH")
                if receipt["source_type"] == "LOCALIZATION_PATCH_APPLY":
                    grant = _json(batch.directory / "payload.json").get("delegated_approval")
                    if grant:
                        validate_delegation(grant, grant.get("actor"))
                confirmed.append(receipt)

        sequence = snapshot["commit_sequence"]
        head = snapshot["latest_commit_id"]
        ready = []
        for receipt in sorted(confirmed, key=lambda r: r["commit_sequence"]):
            if receipt["commit_sequence"] != sequence + 1 or receipt["base_commit_id"] != head:
                raise StorageError("RECOVERY_COMMIT_CHAIN_GAP_OR_FORK")
            if receipt["schema_hash"] != snapshot["schema_hash"]:
                raise StorageError("RECOVERY_SCHEMA_MIGRATION_REQUIRED")
            if receipt["source_type"] not in {*_APPLIERS, "COMMIT_BUNDLE"}:
                raise StorageError("RECOVERY_SOURCE_TYPE_UNKNOWN")
            ready.append(receipt)
            sequence, head = receipt["commit_sequence"], receipt["commit_id"]
        return {"status": "REVIEW_REQUIRED" if unresolved else "READY",
                "backup_id": snapshot["backup_id"], "baseline_commit": snapshot["latest_commit_id"],
                "expected_commit": head, "confirmed": ready, "unconfirmed": unresolved}

    def restore_and_replay(self, name: str, *, backup_id: str | None = None) -> dict:
        plan = self.plan(backup_id=backup_id)
        if plan["unconfirmed"]:
            raise StorageError("RECOVERY_UNCONFIRMED_BATCHES")
        baseline = self.restore.restore(name, backup_id=plan["backup_id"])
        target = Path(baseline["target"])
        applied = []
        with tempfile.TemporaryDirectory(prefix=".rb-", dir=target.parent) as stage:
            local = BatchStagingManager(Path(stage))
            for receipt in plan["confirmed"]:
                batch_id = receipt["batch_id"]
                original = self.staging.read(batch_id)
                if original.read_receipt() != receipt:
                    raise StorageError("RECOVERY_RECEIPT_CHANGED")
                directory = local._directory(batch_id)
                directory.mkdir()
                manifest = _json(original.directory / "batch_manifest.json")
                files = self.staging._files(original.directory)
                if manifest["files"] != files:
                    raise StorageError("RECOVERY_STAGE_INPUT_CHANGED")
                for file in ("batch_manifest.json", *files):
                    shutil.copyfile(original.directory / file, directory / file)
                if local.read(batch_id).evidence_hash != receipt["evidence_hash"]:
                    raise StorageError("RECOVERY_STAGE_COPY_MISMATCH")
                self._replay_batch(target, local, directory, receipt)
                if local.read(batch_id).read_receipt() != receipt:
                    raise StorageError("RECOVERY_REPLAY_RECEIPT_MISMATCH")
                applied.append(batch_id)
        verified = self.restore.manager.verifier.inspect(target, immutable=False)
        if verified["latest_commit_id"] != plan["expected_commit"]:
            raise StorageError("RECOVERY_REPLAY_HEAD_MISMATCH")
        return {**baseline, "status": "REPLAY_VERIFIED", "latest_commit_id": verified["latest_commit_id"],
                "commit_sequence": verified["commit_sequence"], "applied_batches": applied,
                "critical_fingerprints": critical_fingerprints(target, immutable=False),
                "projections": rebuild_recovery_projections(target, verified["latest_commit_id"])}

    @staticmethod
    def _replay_batch(target: Path, local: BatchStagingManager, directory: Path, receipt: dict) -> None:
        payload = _json(directory / "payload.json")
        source_type = receipt["source_type"]
        base = receipt["base_commit_id"]
        if source_type == "COMMIT_BUNDLE":
            # Earlier payloads did not record deterministic products.created_at.
            # Returning REPLAY_VERIFIED for them can silently alter metadata.
            # They require separately authenticated recovery evidence and a
            # controlled manual reconciliation, not an assumed timestamp.
            if payload.get("recovery_format") != 2:
                raise StorageError("RECOVERY_LEGACY_BUNDLE_REQUIRES_EVIDENCE_REVIEW")
            bundle = CommitBundle(**payload["bundle"])
            if bundle.requires_collection_integrity:
                evidence = _json(directory / "qa_evidence.json")
                _restore_metrics(target, bundle.run_id, evidence.get("collection_metrics"))
            resulting = ProductionWriter(target, role="PRIMARY", staging=local).commit(bundle)
        elif source_type == "LOCALIZATION_REGRESSION_REPAIR":
            evidence = _json(directory / "source_manifest.json")["files"]
            if set(evidence) != {"products_normalized.csv", "run_report.json", "qa_report.json"}:
                raise StorageError("RECOVERY_INCIDENT_SNAPSHOT_INCOMPLETE")
            recorded = Path(payload.pop("trusted_snapshot"))
            with tempfile.TemporaryDirectory(prefix=".is-", dir=target.parent) as snapshot_root:
                root = Path(snapshot_root)
                for filename, sha in evidence.items():
                    shutil.copyfile(directory / attachment_filename(sha), root / filename)
                resulting = repair_primary_localization_regression(
                    target, trusted_snapshot=root / "products_normalized.csv", recorded_snapshot=recorded,
                    expected_head=base, staging=local, **payload,
                )["commit_id"]
        else:
            if source_type == "LOCALIZATION_PATCH_APPLY":
                evidence = _json(directory / "qa_evidence.json")
                _restore_patch_inputs(target, payload["patch_ids"], evidence.get("approved_patches"))
                if payload.get("delegated_approval"):
                    registry = evidence.get("delegated_registry")
                    hashes = evidence.get("delegated_evidence_hashes")
                    if not registry or not hashes:
                        raise StorageError("RECOVERY_DELEGATED_REGISTRY_EVIDENCE_MISSING")
                    restore_delegated_registry(target, registry)
                    payload["delegated_evidence_copies"] = {
                        digest: directory / attachment_filename(digest) for digest in hashes
                    }
            applier = _APPLIERS[source_type]
            if source_type != "DETAIL_CORRECTION":
                payload["expected_base_commit_id"] = base
            resulting = applier(target, **payload, staging=local)["commit_id"]
        if resulting != receipt["commit_id"]:
            raise StorageError("RECOVERY_REPLAY_COMMIT_MISMATCH")


_METRIC_COLUMNS = (
    "metric_id", "run_id", "metric_name", "metric_scope", "metric_value", "numerator", "denominator",
    "baseline_7d", "baseline_30d", "delta_7d", "delta_30d", "gate_status", "evidence_json", "created_at",
    "observation_date",
)


def _restore_metrics(target: Path, run_id: str, evidence: list | None) -> None:
    if not evidence or any(set(row) != set(_METRIC_COLUMNS) or row["run_id"] != run_id for row in evidence):
        raise StorageError("RECOVERY_COLLECTION_EVIDENCE_MISSING")
    cols = ",".join(_METRIC_COLUMNS)
    with connect(target) as db:
        db.execute("BEGIN IMMEDIATE")
        existing = [dict(row) for row in db.execute(
            f"SELECT {cols} FROM collection_quality_metrics WHERE run_id=? ORDER BY metric_name,metric_scope",
            (run_id,),
        )]
        if existing:
            if existing != evidence:
                raise StorageError("RECOVERY_COLLECTION_EVIDENCE_CONFLICT")
            return
        placeholders = ",".join("?" for _ in _METRIC_COLUMNS)
        db.executemany(f"INSERT INTO collection_quality_metrics ({cols}) VALUES ({placeholders})",
                       [tuple(row[key] for key in _METRIC_COLUMNS) for row in evidence])

def _restore_patch_inputs(target: Path, patch_ids: list[str], evidence: list | None) -> None:
    if not evidence or [item["patch"]["patch_id"] for item in evidence] != patch_ids:
        raise StorageError("RECOVERY_PATCH_EVIDENCE_MISSING")
    with connect(target) as db:
        db.execute("BEGIN IMMEDIATE")
        for item in evidence:
            patch = item["patch"]
            patch_id = patch["patch_id"]
            events = item.get("events") or []
            previous = None
            for event in events:
                outcome = event.get("event_type")
                if (event.get("patch_id") != patch_id or
                        (outcome != "PATCH_CREATED" if previous is None else
                         outcome not in _TRANSITIONS.get(previous, set()))):
                    raise StorageError("RECOVERY_PATCH_EVENT_CHAIN_INVALID")
                previous = outcome
            if previous != "PATCH_APPROVED":
                raise StorageError("RECOVERY_PATCH_APPROVAL_MISSING")
            existing = db.execute("SELECT * FROM localization_patches WHERE patch_id=?", (patch_id,)).fetchone()
            if existing is None:
                restore_exact_row(db, "localization_patches", patch)
            elif dict(existing) != patch:
                raise StorageError("RECOVERY_PATCH_ROW_CONFLICT")
            existing_events = [dict(row) for row in db.execute(
                "SELECT * FROM localization_patch_events WHERE patch_id=? ORDER BY rowid", (patch_id,),
            )]
            if existing_events != events[:len(existing_events)]:
                raise StorageError("RECOVERY_PATCH_EVENTS_CONFLICT")
            for event in events[len(existing_events):]:
                restore_exact_row(db, "localization_patch_events", event)
