"""Explicit management commands for V5 candidate workspaces."""
from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from datetime import datetime, timezone
from time import monotonic
from pathlib import Path
import shutil
import sqlite3
import sys
import uuid

from .backup_sets import read_json, safe_path, validate_seal
from .kopia_backend import BackendConfig, BackendCredentials, KopiaBackend
from .storage_foundation import StorageError, read_database, sha256_file
from .storage_lifecycle import require_candidate
from .storage_v5_archive import ARCHIVED, ARCHIVE_ATTEMPT, archive_epoch, restore_archived
from .storage_v5_capacity import Budget, CapacityExceeded, TEN_GB, measure
from .storage_v5_changes import ChangeError
from .storage_v5_epoch import Epoch, RecoveryError, epoch_lock, head
from .storage_v5_schema import SchemaMigration


log = logging.getLogger(__name__)


def register(subcommands):
    parser = subcommands.add_parser("storage-v5", help="V5 隔离候选管理")
    parser.add_argument("--scope", type=Path, required=True)
    parser.add_argument("--limit-bytes", type=int, default=TEN_GB)
    commands = parser.add_subparsers(dest="v5_action", required=True)
    commands.add_parser("cutover-check", help="V5.2 read-only evidence inventory")
    capacity = commands.add_parser("capacity")
    capacity.add_argument("--peak-bytes", type=int, default=0)
    capacity.add_argument("--final-bytes", type=int, default=0)
    for action in ("initialize", "check", "restore", "archive", "restore-archive", "retention-preview",
                   "maintenance", "rotation-plan", "rotate", "retire", "release-local-baseline",
                   "place-retention-hold", "journal-release-preview", "release-local-journal",
                   "worker-run", "restore-operation-index", "retention-clearance"):
        command = commands.add_parser(action)
        command.add_argument("--workspace", type=Path, required=True)
        if action == "initialize":
            command.add_argument("--database-id", required=True)
        if action in {"restore", "restore-archive"}:
            command.add_argument("--target", required=True)
            selector = command.add_mutually_exclusive_group(required=True)
            selector.add_argument("--sequence", type=int)
            selector.add_argument("--commit-id")
        if action in {"archive", "restore-archive", "maintenance", "rotate", "retire", "release-local-baseline",
                      "journal-release-preview", "release-local-journal", "restore-operation-index"}:
            command.add_argument("--repository", type=Path, required=True)
            command.add_argument("--repository-id", required=True)
            command.add_argument("--kopia-executable", type=Path, required=True)
            command.add_argument("--timeout-seconds", type=int, default=1800)
        if action == "archive":
            archive_mode = command.add_mutually_exclusive_group()
            archive_mode.add_argument("--resume-only", action="store_true")
            archive_mode.add_argument("--finish-pending", action="store_true")
        if action in {"rotate", "restore-archive"}:
            command.add_argument("--fingerprint-v2", action="store_true")
        if action == "restore-archive":
            command.add_argument("--receipt", type=Path, required=True)
            command.add_argument("--replay-workspace-bytes", type=int)
            command.add_argument("--with-fingerprints", action="store_true")
        if action in {"journal-release-preview", "release-local-journal"}:
            command.add_argument("--epoch-id", required=True)
            command.add_argument("--independent-restore-proof", type=Path, required=True)
        if action == "release-local-journal":
            command.add_argument("--preview-hash", required=True)
        if action == "worker-run":
            command.add_argument("--profile", type=Path, required=True)
            command.add_argument("--force", action="store_true")
            command.add_argument("--reset-retry", action="store_true")
            command.add_argument("--validate-only", action="store_true")
            command.add_argument("--poll-seconds", type=int)
        if action == "restore-operation-index":
            command.add_argument("--index-sha256", required=True)
        if action in {"retention-preview", "retire"}:
            command.add_argument("--restore-proof", action="append", default=[], type=Path)
            command.add_argument("--keep-daily", type=int, default=7)
            command.add_argument("--keep-weekly", type=int, default=4)
            command.add_argument("--keep-monthly", type=int, default=12)
        if action in {"retention-preview", "retire", "place-retention-hold"}:
            command.add_argument("--epoch-id")
        if action == "place-retention-hold":
            command.add_argument("--sequence", type=int, required=True)
            command.add_argument("--authorization-reference", required=True)
        if action in {"retention-preview", "retire"}:
            command.add_argument("--repository-wide", action="store_true")
        if action == "maintenance":
            command.add_argument("--lifecycle-v52", action="store_true")
            command.add_argument("--native-defaults", action="store_true")
            command.add_argument("--restore-proof", action="append", default=[], type=Path)
            command.add_argument("--keep-daily", type=int, default=7)
            command.add_argument("--keep-weekly", type=int, default=4)
            command.add_argument("--keep-monthly", type=int, default=12)
        if action == "retention-preview":
            command.add_argument("--repository", type=Path)
            command.add_argument("--repository-id")
            command.add_argument("--kopia-executable", type=Path)
            command.add_argument("--timeout-seconds", type=int, default=1800)
        if action == "retention-clearance":
            command.add_argument("--preview-hash", required=True)
            command.add_argument("--authorization-reference", required=True)
            command.add_argument("--confirmed-no-business-references", action="store_true", required=True)
        if action == "retire":
            command.add_argument("--clearance", type=Path, required=True)
        if action == "release-local-baseline":
            command.add_argument("--prior-receipt", type=Path, required=True)
            command.add_argument("--independent-restore-proof", type=Path, required=True)
        if action in {"rotate", "rotation-plan"}:
            command.add_argument("--max-age-hours", type=int, default=24)
            command.add_argument("--max-log-bytes", type=int, default=256_000_000)
            command.add_argument("--max-transactions", type=int, default=100)
            command.add_argument("--replay-seconds-per-transaction", type=int, default=2)
            command.add_argument("--max-replay-seconds", type=int, default=300)
            command.add_argument("--migration-plan", type=Path)
            command.add_argument("--migration-sha256")
            command.add_argument("--target-schema-sha256")
        if action == "rotate":
            command.add_argument("--when-due", action="store_true")
            command.add_argument("--expected-epoch-id", required=True)
            command.add_argument("--max-upload-bytes", type=int, default=128 * 1024**2)
            command.add_argument("--allow-full-source-scan", action="store_true")
            command.add_argument("--migration-workspace-bytes", type=int, default=0)


def inspect_epoch(epoch: Epoch):
    with epoch_lock(epoch.lock), read_database(epoch.log) as log, read_database(epoch.database) as working:
        manifest, entries, pending = epoch.verified_chain(log)
        tip = entries[-1][1] if entries else manifest["head"]
        actual = head(working)
        if pending:
            state = "PREPARED_RECONCILIATION_REQUIRED"
        elif actual != tip:
            state = "JOURNAL_TIP_MISMATCH"
        else:
            state = "CURRENT"
        archive_sequence = None
        checkpoints = [manifest["head"], *(item for _, item in entries)]
        for path in epoch.archive.glob("receipt-*.json"):
            receipt = validate_seal(read_json(safe_path(path)), ARCHIVED)
            sequence = receipt["tip"]["sequence"]
            if (sequence not in range(len(checkpoints)) or receipt["tip"] != checkpoints[sequence]
                    or receipt["baseline_id"] != manifest["baseline_id"]):
                raise RecoveryError("ARCHIVE_RECEIPT_NOT_ON_ACTIVE_CHAIN")
            archive_sequence = max(archive_sequence or 0, sequence)
        lag_count = tip["sequence"] - (archive_sequence or 0)
        lag_bytes = log.execute("SELECT coalesce(sum(length(payload)),0) FROM transactions "
                                "WHERE state='COMMITTED' AND sequence>?", (archive_sequence or 0,)).fetchone()[0]
        lag_seconds = None
        if lag_count:
            unarchived = entries[archive_sequence or 0][0]
            first_time = datetime.fromisoformat(unarchived["created_at"])
            lag_seconds = max(0, int((datetime.now(timezone.utc) - first_time).total_seconds()))
        archive_attempt = None
        for path in epoch.archive.glob("attempt-*.started.json"):
            started = validate_seal(read_json(safe_path(path)), ARCHIVE_ATTEMPT)
            sequence = started["tip"]["sequence"]
            if started["state"] != "STARTED" or started["tip"] not in checkpoints:
                raise RecoveryError("ARCHIVE_ATTEMPT_NOT_ON_ACTIVE_CHAIN")
            if archive_sequence is not None and sequence <= archive_sequence:
                continue
            if archive_attempt is not None and started["time"] <= archive_attempt["started_at"]:
                continue
            failed_path = path.with_name(path.name.removesuffix(".started.json") + ".failed.json")
            archive_attempt = {"state": "INTERRUPTED_OR_UNCONFIRMED", "sequence": sequence,
                               "started_at": started["time"]}
            if failed_path.exists():
                failure = validate_seal(read_json(safe_path(failed_path)), ARCHIVE_ATTEMPT)
                if (failure["state"] != "FAILED" or failure["tip"] != started["tip"]
                        or failure["repository_id"] != started["repository_id"]):
                    raise RecoveryError("ARCHIVE_ATTEMPT_FAILURE_MISMATCH")
                archive_attempt.update(state="FAILED", failed_at=failure["time"],
                                       error_type=failure["error_type"])
        return {"status": "PASS" if state == "CURRENT" else "BLOCKED", "state": state,
                "baseline_id": manifest["baseline_id"], "baseline_sha256": manifest["sha256"],
                "journal_tip": tip, "database_head": actual,
                "last_archived_sequence": archive_sequence,
                "unarchived_transactions": lag_count, "oldest_unarchived_seconds": lag_seconds,
                "unarchived_bytes": lag_bytes,
                "archive_attempt": archive_attempt}


def backend_config(args, scope: Path, *, external_archive=None):
    repository = safe_path(args.repository, file=False)
    if external_archive is not None:
        external_archive.verify(scope, repository, args.repository_id)
    elif not repository.is_relative_to(scope) or repository == scope:
        raise RecoveryError("V5_REPOSITORY_OUTSIDE_CAPACITY_SCOPE")
    cli = safe_path(args.kopia_executable)
    if not 1 <= args.timeout_seconds <= 86400:
        raise RecoveryError("V5_KOPIA_TIMEOUT_OUTSIDE_RANGE")
    return BackendConfig(enabled=True, repository_path=str(repository), cli_path=str(cli),
                         expected_repository_id=args.repository_id, timeout_seconds=args.timeout_seconds,
                         content_cache_limit_mib=0, metadata_cache_limit_mib=32)


def verify_scope(path: Path):
    return require_candidate(safe_path(path, file=False))


def require_isolated_outputs(epoch: Epoch, cfg: dict, *extra: Path) -> None:
    project = Path(cfg["project_root"]).resolve()
    configured = (project / Path(path) for path in cfg["paths"].values()
                  if isinstance(path, (str, Path)))
    if any(not path.resolve().is_relative_to(epoch.scratch) for path in (project, *configured, *extra)):
        raise ValueError("STORAGE_V5_RUNTIME_PATH_OUTSIDE_ISOLATED_SCOPE")


def require_recovery_outputs(epoch: Epoch, cfg: dict, *extra: Path) -> None:
    from .storage_v52_production import ProductionEpoch

    if not isinstance(epoch, ProductionEpoch):
        require_isolated_outputs(epoch, cfg, *extra)
        return
    project = epoch.binding.paths.root
    durable_paths = {key: value for key, value in (cfg.get("paths") or {}).items() if key != "temp"}
    if (durable_paths != epoch.binding.approved_paths
            or Path(cfg["project_root"]).resolve() != project or any(
            path.resolve() != project and not path.resolve().is_relative_to(project / "runtime")
            for path in extra)):
        raise RecoveryError("V52_PRODUCTION_RUNTIME_OUTPUT_OUTSIDE_DEPLOYMENT")


def shared_baseline(epoch: Epoch) -> dict:
    proof = inspect_epoch(epoch)
    if proof["status"] != "PASS" or sha256_file(safe_path(epoch.base)) != proof["baseline_sha256"]:
        raise RecoveryError("SHARED_RECOVERY_BASELINE_NOT_VERIFIED")
    return {**proof, "strategy": "STORAGE_V5_SHARED_BASELINE"}


def configured_candidate(cfg: dict, database: Path):
    settings = cfg.get("storage_v5")
    if settings is None:
        return None
    if not isinstance(settings, dict) or type(settings.get("enabled", False)) is not bool:
        raise RecoveryError("V5_STORAGE_PROFILE_INVALID")
    if not settings.get("enabled", False):
        return None
    if settings.get("mode") != "isolated-candidate":
        raise RecoveryError("V5_PRODUCTION_ACTIVATION_NOT_AVAILABLE")
    if any(not isinstance(settings.get(key), str) or not settings[key] for key in ("scope", "workspace")):
        raise RecoveryError("V5_STORAGE_PROFILE_PATHS_REQUIRED")
    scope = verify_scope(Path(settings["scope"]))
    budget = Budget(scope, limit=settings.get("limit_bytes", TEN_GB))
    epoch = Epoch(scope, Path(settings["workspace"]), budget=budget,
                  transaction_reservation=settings.get("transaction_reservation_bytes", 64 * 1024**2),
                  existing_database=candidate_database_path(settings))
    if database.resolve() != epoch.database:
        raise RecoveryError("V5_CONFIGURED_DATABASE_IDENTITY_MISMATCH")
    if "archive" in settings:
        from .storage_v51_worker import configured_coordinator
        epoch.coordinator = configured_coordinator(epoch, settings)
    return epoch


def configured_recovery(cfg: dict, database: Path):
    settings = cfg.get("storage_v5")
    if isinstance(settings, dict) and settings.get("enabled") is True and settings.get("mode") == "production":
        from .storage_v52_production import open_production_epoch

        return open_production_epoch(cfg, database)
    return configured_candidate(cfg, database)


def candidate_database_path(settings):
    value = settings.get("existing_database")
    if value is None:
        return None
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise RecoveryError("V5_CANDIDATE_EXISTING_DATABASE_INVALID")
    return Path(value)


def _rotation_plan(epoch, args):
    from .storage_v5_rotation import rotation_due

    return rotation_due(epoch, max_age_hours=args.max_age_hours, max_log_bytes=args.max_log_bytes,
                        max_transactions=args.max_transactions,
                        replay_seconds_per_transaction=args.replay_seconds_per_transaction,
                        max_replay_seconds=args.max_replay_seconds)


def _close_kopia_session(backend, scope, workspace):
    verified_cache = None
    before = 0
    issue = None
    try:
        owner = safe_path(workspace, file=False)
        name = owner.name.removeprefix("kopia-session-")
        if (owner.parent != scope or owner != backend.workspace
                or owner.name != f"kopia-session-{uuid.UUID(hex=name).hex}"):
            raise RecoveryError("V5_KOPIA_CACHE_OWNERSHIP_UNPROVEN")
        verified_cache = safe_path(owner / "cache", file=False)
        if verified_cache.exists():
            for path in verified_cache.rglob("*"):
                if path.is_file():
                    safe_path(path)
            before = measure(verified_cache).physical_bytes
    except (StorageError, RecoveryError, ValueError, OSError) as error:
        issue = str(error)
    disconnected = backend.disconnect()
    if disconnected["status"] != "DISCONNECTED":
        raise RecoveryError("V5_KOPIA_SESSION_DISCONNECT_UNCONFIRMED")
    if issue:
        return {"status": "RETAINED_FOR_REVIEW", "reason": issue}
    try:
        cache = safe_path(verified_cache, file=False)
        if not cache.exists():
            return {"status": "RELEASED_BY_DISCONNECT" if before else "ABSENT", "released_bytes": before}
        # Measure walks with link/reparse checks before the narrowly scoped
        # deletion. The caller still holds the candidate capacity lock.
        previous = measure(cache)
        for path in cache.rglob("*"):
            if path.is_file():
                safe_path(path)
        shutil.rmtree(cache)
        return {"status": "RELEASED", "released_bytes": previous.physical_bytes}
    except (StorageError, RecoveryError, ValueError, OSError) as error:
        return {"status": "RETAINED_FOR_REVIEW", "reason": str(error)}


def _finish_kopia(backend, scope, workspace, lease):
    # Include the cache in the measured peak even on an idempotent result that
    # needed no replay callbacks. Still disconnect if the probe rejects it.
    try:
        lease.check()
    finally:
        release = _close_kopia_session(backend, scope, workspace)
    return release


@contextmanager
def _cleanup_kopia_failure(backend, scope, workspace):
    try:
        yield
    except BaseException:
        try:
            release = _close_kopia_session(backend, scope, workspace)
            if release["status"] == "RETAINED_FOR_REVIEW":
                log.warning("Kopia session cache retained for isolated review")
        except Exception as error:
            log.warning("Kopia session cleanup did not finish: %s", type(error).__name__)
        raise


def run(args, *, credentials_override=None, epoch_override=None, external_archive=None, production=None):
    if production is None:
        scope = verify_scope(args.scope)
        budget = Budget(scope, limit=args.limit_bytes)
    else:
        from .storage_v52_production import ProductionArchiveBinding

        if (not isinstance(production, ProductionArchiveBinding) or credentials_override is not None
                or external_archive is not None):
            raise RecoveryError("V52_PRODUCTION_WORKER_OVERRIDE_FORBIDDEN")
        epoch = production.worker_epoch(args, epoch_override)
        scope, budget = epoch.scratch, epoch.budget
        external_archive = production
    if args.v5_action == "cutover-check":
        from .storage_v52_readiness import inspect_cutover_evidence
        return inspect_cutover_evidence(scope)
    if args.v5_action == "capacity":
        report = budget.inspect(peak=args.peak_bytes, final=args.final_bytes)
        allowed = (report["projected_peak_bytes"] <= budget.limit
                   and report["volume_free_bytes"] >= args.peak_bytes)
        return {"status": "PASS" if allowed else "BLOCKED", "budget_admits_task": allowed, **report}
    if production is None:
        if epoch_override is None:
            epoch = Epoch(scope, args.workspace, budget=budget)
        else:
            if (not isinstance(epoch_override, Epoch) or epoch_override.existing_database is None
                    or epoch_override.scratch != scope or epoch_override.root != safe_path(args.workspace, file=False)
                    or epoch_override.budget.limit != budget.limit):
                raise RecoveryError("V5_EPOCH_OVERRIDE_IDENTITY_MISMATCH")
            epoch = epoch_override.reopen()
    migration = None
    if args.v5_action in {"rotation-plan", "rotate"}:
        selection = (args.migration_plan, args.migration_sha256, args.target_schema_sha256)
        if any(value is not None for value in selection):
            if not all(selection):
                raise RecoveryError("V5_SCHEMA_MIGRATION_APPROVAL_REQUIRED")
            migration = SchemaMigration.load(args.migration_plan, scope, args.migration_sha256,
                                             args.target_schema_sha256)
    match args.v5_action:
        case "worker-run":
            import yaml
            from .storage_v51_worker import configured_coordinator, serve_archive_worker

            if args.poll_seconds is not None and (args.validate_only or args.force or args.reset_retry):
                raise RecoveryError("V52_ARCHIVE_SERVICE_REQUIRES_PERSISTENT_RETRY_POLICY")
            profile = safe_path(args.profile)
            if not profile.is_relative_to(scope):
                raise RecoveryError("V51_ARCHIVE_PROFILE_OUTSIDE_SCOPE")
            config = yaml.safe_load(profile.read_text(encoding="utf-8-sig"))
            settings = config.get("storage_v5") if isinstance(config, dict) else None
            if (not isinstance(settings, dict) or settings.get("enabled") is not True
                    or settings.get("mode") != "isolated-candidate"):
                raise RecoveryError("V51_ARCHIVE_PROFILE_NOT_ENABLED")
            for key, actual in (("scope", scope), ("workspace", epoch.root)):
                if key in settings and (not isinstance(settings[key], str)
                                        or safe_path(Path(settings[key]), file=False) != actual):
                    raise RecoveryError("V51_ARCHIVE_PROFILE_SCOPE_MISMATCH")
            profile_limit = settings.get("limit_bytes", TEN_GB)
            if type(profile_limit) is not int or not 0 < profile_limit <= TEN_GB:
                raise RecoveryError("V51_ARCHIVE_PROFILE_LIMIT_INVALID")
            epoch = Epoch(scope, epoch.root, budget=Budget(scope, limit=min(budget.limit, profile_limit)),
                          existing_database=candidate_database_path(settings),
                          transaction_reservation=settings.get("transaction_reservation_bytes", 64 * 1024**2))
            coordinator = configured_coordinator(epoch, settings)
            if coordinator is None:
                raise RecoveryError("V51_ARCHIVE_PROFILE_NOT_ENABLED")
            if args.validate_only:
                return {"status": "PASS", "mode": "isolated-candidate", "worker": "CONFIGURED"}
            if args.poll_seconds is not None:
                return {"status": "PASS", **serve_archive_worker(coordinator, poll_seconds=args.poll_seconds)}
            report = coordinator.tick(force=args.force, reset_retry=args.reset_retry)
            return {"status": "PASS" if report["state"] in {"ARCHIVED", "PENDING_ARCHIVE"} else "BLOCKED", **report}
        case "initialize":
            return {"status": "PASS", "baseline": epoch.initialize(database_id=args.database_id)}
        case "check":
            return inspect_epoch(epoch)
        case "restore":
            base = epoch.base.stat().st_size
            with budget.admit(peak=2 * base + 16 * 1024**2, final=base + 16 * 1024**2):
                return epoch.restore(epoch.root / args.target, sequence=args.sequence, commit_id=args.commit_id)
        case "retention-preview":
            from .storage_v5_retention import plan
            if not getattr(args, "repository_wide", False):
                return plan(epoch, args.restore_proof, epoch_id=args.epoch_id,
                            daily=args.keep_daily, weekly=args.keep_weekly, monthly=args.keep_monthly)
        case "retention-clearance":
            from .storage_v52_retention import issue_clearance
            with budget.admit(peak=1024**2, final=1024**2):
                return issue_clearance(epoch, args.preview_hash, args.authorization_reference)
        case "place-retention-hold":
            from .storage_v5_retention import hold_recovery_point
            with budget.admit(peak=1024**2, final=1024**2):
                return hold_recovery_point(epoch, args.sequence, args.authorization_reference, epoch_id=args.epoch_id)
        case "rotation-plan":
            result = _rotation_plan(epoch, args)
            if migration is not None and result["head"]["schema_hash"] != migration.target_schema_hash:
                result["due"].append("SCHEMA_MIGRATION")
            return result
    if args.v5_action == "rotate" and args.when_due and migration is None:
        plan = _rotation_plan(epoch, args)
        # A changed epoch still goes through the rotator to prove the previous
        # switch or reject an unexpected cycle. Do not mask it as "not due".
        if plan["epoch_id"] == args.expected_epoch_id and not plan["due"]:
            return {**plan, "outcome": "NOT_DUE"}
    if getattr(args, "repository_wide", False):
        if args.epoch_id or not all((args.repository, args.repository_id, args.kopia_executable)):
            raise RecoveryError("V52_RETENTION_REPOSITORY_ARGUMENTS_INVALID")
    if external_archive is not None and args.v5_action not in {
        "archive", "rotate", "restore-archive", "restore-operation-index",
        "release-local-baseline", "journal-release-preview", "release-local-journal",
    }:
        raise RecoveryError("V5_EXTERNAL_ARCHIVE_ACTION_NOT_AUTHORIZED")
    config = backend_config(args, scope, external_archive=external_archive)
    workspace = scope / f"kopia-session-{uuid.uuid4().hex}"
    if production is None:
        credentials = credentials_override or BackendCredentials.from_environment("filesystem")
        backend = KopiaBackend(config, credentials, workspace)
    else:
        backend = production.client(workspace, timeout_seconds=config.timeout_seconds)
    if external_archive is not None:
        backend.snapshot_admission = external_archive.admit_snapshot
    def session_cleanup():
        return _cleanup_kopia_failure(backend, scope, workspace)

    # Cache caps do not cover all indexes and packs. Reserve additional workspace.
    overhead = 192 * 1024**2
    if getattr(args, "repository_wide", False):
        from .storage_v52_retention import StorageRetentionCoordinator

        with budget.admit(peak=overhead, final=overhead) as lease, session_cleanup():
            backend.connect(readonly=args.v5_action == "retention-preview")
            coordinator = StorageRetentionCoordinator(epoch, backend, daily=args.keep_daily,
                                                      weekly=args.keep_weekly, monthly=args.keep_monthly)
            if args.v5_action == "retention-preview":
                result = coordinator.preview(args.restore_proof)
            else:
                clearance_path = safe_path(args.clearance)
                if not clearance_path.is_relative_to(scope):
                    raise RecoveryError("V5_RETIREMENT_CLEARANCE_OUTSIDE_SCOPE")
                result = coordinator.retire(read_json(clearance_path), args.restore_proof,
                                            failpoint=lambda _: lease.check())
            cache = _finish_kopia(backend, scope, workspace, lease)
        return {"status": "PASS", **result, "session_cache": cache}
    if args.v5_action in {"journal-release-preview", "release-local-journal", "restore-operation-index"}:
        with budget.admit(peak=overhead, final=overhead) as lease, session_cleanup():
            backend.connect(readonly=True)
            if args.v5_action == "restore-operation-index":
                from .storage_v51_index import recover_segment
                result = recover_segment(epoch, backend, args.index_sha256)
            else:
                from .storage_v51_lifecycle import release_local_journal
                result = release_local_journal(epoch, backend, args.epoch_id, args.independent_restore_proof,
                                               preview_hash=getattr(args, "preview_hash", None))
            cache = _finish_kopia(backend, scope, workspace, lease)
        return {"status": "PASS", "receipt": result, "session_cache": cache}
    if args.v5_action == "release-local-baseline":
        from .storage_v5_retention import release_local_baseline

        with budget.admit(peak=overhead, final=overhead) as lease, session_cleanup():
            backend.connect(readonly=True)
            result = release_local_baseline(epoch, backend, args.prior_receipt, args.independent_restore_proof)
            cache = _finish_kopia(backend, scope, workspace, lease)
        return {"status": "PASS", "receipt": result, "capacity": lease.current, "session_cache": cache}
    if args.v5_action == "retire":
        from .storage_v5_retention import retire
        clearance_path = safe_path(args.clearance)
        if not clearance_path.is_relative_to(scope):
            raise RecoveryError("V5_RETIREMENT_CLEARANCE_OUTSIDE_SCOPE")
        with budget.admit(peak=overhead, final=overhead) as lease, session_cleanup():
            backend.connect()
            result = retire(epoch, backend, read_json(clearance_path), args.restore_proof, epoch_id=args.epoch_id,
                            daily=args.keep_daily, weekly=args.keep_weekly, monthly=args.keep_monthly)
            cache = _finish_kopia(backend, scope, workspace, lease)
        return {**result, "session_cache": cache}
    if args.v5_action == "rotate":
        from .storage_v5_rotation import rotate, staged_rotation_head
        max_upload = args.max_upload_bytes
        if max_upload < 1024**2:
            raise RecoveryError("ROTATION_UPLOAD_LIMIT_TOO_SMALL")
        growth = args.migration_workspace_bytes
        if growth < 0 or (migration is None and growth) or (migration is not None and growth < 16 * 1024**2):
            raise RecoveryError("V5_SCHEMA_MIGRATION_WORKSPACE_INVALID")
        staged = staged_rotation_head(epoch, expected_epoch_id=args.expected_epoch_id,
                                      repository=config.expected_repository_id, migration=migration)
        if args.allow_full_source_scan and staged is None:
            raise RecoveryError("ROTATION_FULL_SCAN_REQUIRES_VERIFIED_STAGE")
        copy_reservation = 0 if staged is not None else epoch.database.stat().st_size
        reserve = copy_reservation + 2 * max_upload + overhead + growth
        with budget.admit(peak=reserve, final=reserve) as lease, session_cleanup():
            backend.connect()
            upload_limit = max_upload
            if args.allow_full_source_scan:
                upload_limit = max(max_upload, epoch.database.stat().st_size + growth + 128 * 1024**2)
                backend.snapshot_capacity_probe = lambda: lease.check(additional=64 * 1024**2)
            def checkpoint(stage):
                if stage != "rotation-copy-progress":
                    lease.check()
            result = rotate(epoch, backend, expected_epoch_id=args.expected_epoch_id,
                            max_upload_bytes=upload_limit, failpoint=checkpoint, staged_predecessor=staged,
                            migration=migration, fingerprint_v2=getattr(args, "fingerprint_v2", False))
            cache = _finish_kopia(backend, scope, workspace, lease)
        return {**result, "capacity": {**lease.current, "observed_peak_bytes": lease.observed_peak_bytes,
                                      "admitted_peak_bytes": lease.admission["projected_peak_bytes"]},
                "reused_staged_baseline": staged is not None, "full_source_scan": args.allow_full_source_scan,
                "session_cache": cache}
    if args.v5_action == "maintenance" and getattr(args, "lifecycle_v52", False):
        from .storage_v52_maintenance import StorageMaintenanceManager
        from .storage_v52_retention import StorageRetentionCoordinator

        retention = StorageRetentionCoordinator(epoch, backend, daily=args.keep_daily,
                                                weekly=args.keep_weekly, monthly=args.keep_monthly)
        with session_cleanup():
            manager = StorageMaintenanceManager(epoch, backend, retention, proof_files=args.restore_proof)
            result = manager.run(native_defaults=args.native_defaults)
            cache = _close_kopia_session(backend, scope, workspace)
        return {**result, "session_cache": cache}
    if args.v5_action == "maintenance":
        if (epoch.root / "retention-v52").is_dir():
            raise RecoveryError("V52_MAINTENANCE_LIFECYCLE_REQUIRED")
        archive_bytes = measure(Path(config.repository_path)).charged_bytes
        with budget.admit(peak=archive_bytes + overhead, final=archive_bytes + overhead) as lease, session_cleanup():
            backend.connect()
            result = backend.full_maintenance()
            cache = _finish_kopia(backend, scope, workspace, lease)
        return {**result, "capacity": lease.current, "session_cache": cache}
    if args.v5_action == "archive":
        base_bytes = epoch.base.stat().st_size
        journal_bytes = epoch.log.stat().st_size
        # The baseline is streamed from its existing directory. Only the
        # journal gets a second local file and the repository writes new packs.
        with budget.admit(peak=base_bytes + 3 * journal_bytes + overhead,
                          final=base_bytes + 2 * journal_bytes + overhead) as lease, session_cleanup():
            backend.connect()
            lease.check()
            receipt = archive_epoch(epoch, backend, upload_limit_bytes=3 * 1024**3,
                                    resume_only=args.resume_only, finish_pending=getattr(args, "finish_pending", False),
                                    failpoint=lambda _: lease.check())
            cache = _finish_kopia(backend, scope, workspace, lease)
        return {"status": "PASS", "receipt": receipt, "capacity": lease.current, "session_cache": cache}
    receipt_file = safe_path(args.receipt)
    if not receipt_file.is_relative_to(scope):
        raise RecoveryError("V5_ARCHIVE_RECEIPT_OUTSIDE_SCOPE")
    receipt = validate_seal(read_json(receipt_file), ARCHIVED)
    # The archived SQLite size is carried by the receipt, not allowed to come
    # from the caller as an optimistic estimate.
    size = receipt["baseline_bytes"] + receipt["journal_bytes"]
    replay = args.replay_workspace_bytes
    if replay is not None and not 16 * 1024**2 <= replay <= budget.limit:
        raise RecoveryError("V5_REPLAY_RESERVATION_OUTSIDE_RANGE")
    peak = size + (size if replay is None else replay) + overhead
    final = size + overhead + (0 if replay is None else replay)
    with budget.admit(peak=peak, final=final) as lease, session_cleanup():
        backend.connect(readonly=True)
        lease.check()
        last_sample = 0.0

        def check_during_replay():
            nonlocal last_sample
            if monotonic() - last_sample >= 0.25:
                lease.check()
                last_sample = monotonic()

        result = restore_archived(epoch, backend, receipt, epoch.root / args.target,
                                  sequence=args.sequence, commit_id=args.commit_id,
                                  failpoint=lambda _: lease.check(),
                                  max_target_bytes=None if replay is None else receipt["baseline_bytes"] + replay,
                                  capacity_probe=None if replay is None else check_during_replay,
                                  with_fingerprints=getattr(args, "with_fingerprints", False),
                                  fingerprint_v2=getattr(args, "fingerprint_v2", False))
        cache = _finish_kopia(backend, scope, workspace, lease)
    return {**result, "session_cache": cache,
            "capacity": {**lease.current, "observed_peak_bytes": lease.observed_peak_bytes,
                                  "admitted_peak_bytes": lease.admission["projected_peak_bytes"]}}


def execute(args):
    try:
        result = run(args)
    except (StorageError, RecoveryError, ChangeError, CapacityExceeded, OSError, ValueError,
            sqlite3.Error, KeyError) as error:
        result = {"status": "BLOCKED", "reason": str(error)}
        if isinstance(error, CapacityExceeded):
            result["capacity"] = error.report
        print(json.dumps(result, ensure_ascii=True), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=True))
    return 0 if result.get("status") == "PASS" else 2
