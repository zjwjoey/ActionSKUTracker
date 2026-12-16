"""Configured local-SQLite backup commands, separate from legacy storage tools."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
import shutil
from zoneinfo import ZoneInfo

from ..config import load_settings
from ..database.integration import database_path
from .backup_manager import BackupManager, _exclusive_lock, _json
from .backup_restore import BackupRestoreManager
from .backup_run_status import BackupRunStatus
from .batch_recovery import BatchRecovery
from .batch_staging import BatchCoverageManager, staging_from_config
from .incident_recovery import prepare_localization_incident
from .storage_foundation import StorageError
from .storage_migration import prepare_storage_migration


def add_commands(parser) -> None:
    commands = parser.add_subparsers(dest="backup_action", required=True)
    for name in ("status", "list", "reconcile"):
        commands.add_parser(name)
    for name in ("migrate-preview", "initialize-ledger"):
        migrate = commands.add_parser(name)
        migrate.add_argument("--expected-head", required=True)
        migrate.add_argument("--rollback", required=True, type=Path)
    run = commands.add_parser("run")
    run.add_argument("--force-reason")
    verify = commands.add_parser("verify")
    verify.add_argument("--backup-id")
    for name in ("restore-preview", "restore", "restore-replay"):
        restore = commands.add_parser(name)
        restore.add_argument("--backup-id")
        restore.add_argument("--name", required=True)
    incident = commands.add_parser("prepare-localization-incident")
    incident.add_argument("--name", required=True)
    incident.add_argument("--affected-run", required=True)
    incident.add_argument("--expected-head", required=True)
    incident.add_argument("--trusted-snapshot", required=True, type=Path)
    incident.add_argument("--reason", required=True)
    recovery_plan = commands.add_parser("recovery-plan")
    recovery_plan.add_argument("--backup-id")
    cleanup = commands.add_parser("cleanup-preview")
    cleanup.add_argument("--batch-id", required=True)


def run_command(args) -> dict:
    cfg = load_settings(path=args.config)
    db_path = database_path(cfg)
    staging = staging_from_config(cfg, db_path)
    if staging is None:
        raise StorageError("STORAGE_V1_NOT_ENABLED")
    policy = cfg["sqlite_backup_v1"]
    exact_replay = policy.get("exact_daily_replay", False)
    if type(exact_replay) is not bool:
        raise StorageError("EXACT_DAILY_REPLAY_POLICY_INVALID")
    companion = None
    if type(policy.get("preserve_projection_materials", False)) is not bool:
        raise StorageError("PROJECTION_POLICY_INVALID")
    if policy.get("preserve_projection_materials") is True:
        from .projection_companion import ProjectionCompanion
        paths = cfg.get("paths", {})
        if not all(paths.get(key) for key in ("master", "state")):
            raise StorageError("PROJECTION_PATHS_REQUIRED")
        state = Path(paths["state"])
        companion = ProjectionCompanion(db_path, staging.root.parent,
            {"master": Path(paths["master"]), "known": state / "known_skus.csv",
             "offline": state / "offline_skus.csv"})
    manager = BackupManager(db_path, staging.root.parent, keep=policy.get("keep_latest", 1),
                            max_seconds=policy.get("max_copy_seconds", 900),
                            reserve_bytes=policy.get("reserve_bytes", 64 * 1024**2),
                            companion_publisher=companion)
    command = args.backup_action
    backup_status = BackupRunStatus(cfg.get("paths", {}).get("state"))
    if command in {"migrate-preview", "initialize-ledger"}:
        root = policy.get("restore_root")
        if not root or not Path(root).is_absolute():
            raise StorageError("RESTORE_ROOT_REQUIRED")
        return prepare_storage_migration(
            source=db_path, rollback=args.rollback, state=Path(cfg["paths"]["state"]),
            scratch=Path(root), expected_head=args.expected_head,
            initialize=command == "initialize-ledger",
        )
    if command == "run":
        zone = ZoneInfo(policy.get("timezone", "Asia/Shanghai"))
        return backup_status.run(manager, datetime.now(zone).date(), force_reason=args.force_reason)
    if command == "reconcile":
        manager.reconcile()
        with _exclusive_lock(manager.root / "locks" / "backup.lock"):
            copies = [manager.verify(backup_id)["covered_batches"] for backup_id in manager._current()]
            common = {key: value for key, value in copies[0].items()
                      if all(copy.get(key) == value for copy in copies[1:])} if copies else {}
            result = staging.reconcile_receipts(db_path, covered_payloads=common)
        return {"status": "RECONCILED", **result}
    if command in {"restore-preview", "restore", "restore-replay", "recovery-plan",
                   "prepare-localization-incident"}:
        root = policy.get("restore_root")
        if not root or not Path(root).is_absolute():
            raise StorageError("RESTORE_ROOT_REQUIRED")
        restore = BackupRestoreManager(manager, Path(root))
        if command == "prepare-localization-incident":
            return prepare_localization_incident(
                restore, name=args.name, expected_head=args.expected_head, affected_run=args.affected_run,
                trusted_snapshot=args.trusted_snapshot, reason=args.reason,
            )
        recovery = BatchRecovery(restore, staging, experimental_daily_replay=exact_replay)
        if command == "recovery-plan":
            return recovery.plan(backup_id=args.backup_id)
        companion_manifest = None
        if companion is not None and command in {"restore-preview", "restore", "restore-replay"}:
            retained = manager._current()
            selected = args.backup_id or (retained[0] if retained else None)
            if selected not in retained:
                raise StorageError("BACKUP_NOT_RETAINED")
            companion_manifest = companion.verify(manager.verify(selected))
        if command == "restore-replay":
            result = recovery.restore_and_replay(
                args.name, backup_id=selected if companion_manifest is not None else args.backup_id)
            if companion_manifest is not None:
                result["projection_companion"] = companion_manifest
                result["projection_companion_scope"] = "BASELINE_ONLY_REVIEW_AFTER_REPLAY"
            return result
        operation = restore.preview if command == "restore-preview" else restore.restore
        result = operation(args.name, backup_id=selected if companion_manifest is not None else args.backup_id)
        if companion_manifest is not None:
            result["projection_companion"] = companion_manifest
            result["projection_companion_scope"] = "MATCHING_BACKUP_BASELINE"
        return result
    if command == "cleanup-preview":
        receipt = BatchCoverageManager(manager, staging).verify_retained(args.batch_id)
        return {**receipt, "cleanup_authorized": False, "publication": "PREVIEW_ONLY",
                "remaining_clearance": ["RETENTION_OWNERSHIP", "REFERENCE_CLOSURE", "OPERATOR_APPROVAL"]}

    if not manager.root.is_dir():
        if command == "status":
            return {"status": "BACKUP_ARCHIVE_UNAVAILABLE", **backup_status.latest()}
        raise StorageError("BACKUP_ARCHIVE_UNAVAILABLE")
    lock = manager.root / "locks" / "backup.lock"
    if not lock.is_file():
        if command == "status" and not manager.current_path.exists():
            return {"status": "NOT_INITIALIZED", **backup_status.latest()}
        raise StorageError("BACKUP_LOCK_UNAVAILABLE")
    with _exclusive_lock(lock):
        ids = manager._current()
        if command == "list":
            summaries = [_summary(_json(manager._paths(backup_id)[2])) for backup_id in ids]
            return {"status": "LIST", "retained": summaries}
        if command == "verify":
            selected = args.backup_id or (ids[0] if ids else None)
            if selected not in ids:
                raise StorageError("BACKUP_NOT_RETAINED")
            receipt = manager.verify(selected)
            summary = _summary(receipt)
            if companion is not None:
                companion.verify(receipt)
                summary["projection_companion"] = "VERIFIED"
            return summary
        if companion is not None and ids:
            companion.verify(manager.verify(ids[0]))
        return {"status": "PENDING_RECONCILE" if manager.pending_path.exists() else "IDLE",
                "current": _summary(_json(manager._paths(ids[0])[2])) if ids else None,
                "archive_free_bytes": shutil.disk_usage(manager.root).free,
                "batch_staging_bytes": staging.disk_usage(),
                "batch_staging_limit_bytes": staging.max_bytes,
                **backup_status.latest()}


def _summary(receipt: dict) -> dict:
    return {key: value for key, value in receipt.items() if key != "covered_batches"}
