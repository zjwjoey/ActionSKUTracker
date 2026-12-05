"""Durable isolated archive queue, cooperative worker and write admission."""
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import re
from threading import Event
from uuid import uuid4

from .backup_sets import read_json, safe_path, seal, validate_seal, write_immutable
from .storage_v5_archive import ARCHIVED, pending_prefix_sequences
from .kopia_backend import BackendCredentials, BackendError
from .storage_v5_capacity import CapacityExceeded
from .storage_v5_epoch import Epoch, RecoveryError, connection, epoch_lock


log = logging.getLogger(__name__)
STATE = "STORAGE_V51_ARCHIVE_WORKER_V1"
SERVICE_STATE = "STORAGE_V52_ARCHIVE_SERVICE_V1"


def _replace_state(path, result):
    target = safe_path(path, file=False)
    temporary = target.with_name(f".worker-{uuid4().hex}.json")
    write_immutable(temporary, result)
    os.replace(temporary, target)
    return result


def serve_archive_worker(coordinator, *, poll_seconds, stop=None):
    """Resume the durable queue on startup and hold one supervisor lock per workspace."""
    if type(poll_seconds) is not int or not 1 <= poll_seconds <= 3600:
        raise RecoveryError("V52_ARCHIVE_SERVICE_POLL_INTERVAL_INVALID")
    stop = stop if stop is not None else Event()
    workspace = coordinator.epoch.root
    instance = uuid4().hex
    service_state = workspace / "archive-service.json"
    stop_request = workspace / "archive-service-stop.json"

    def requested_stop():
        if stop.is_set():
            return True
        if not stop_request.exists():
            return False
        request = read_json(safe_path(stop_request))
        if not isinstance(request, dict):
            raise RecoveryError("V52_ARCHIVE_SERVICE_STOP_REQUEST_INVALID")
        return request.get("contract") == SERVICE_STATE and request.get("stop_instance") == instance

    def publish(phase, outcome=None, error_type=None):
        report = seal({"contract": SERVICE_STATE, "phase": phase, "instance": instance,
                       "pid": os.getpid(), "reported_at": datetime.now(timezone.utc).isoformat(),
                       "poll_seconds": poll_seconds, "outcome": outcome, "error_type": error_type})
        return _replace_state(service_state, report)

    with epoch_lock(workspace / "archive-service.lock"):
        last = None
        try:
            publish("STARTING")
            first = True
            while not requested_stop():
                try:
                    last = coordinator.tick(force=first)
                    first = False
                except RecoveryError as error:
                    if str(error) != "RECOVERY_WRITER_ACTIVE":
                        raise
                    last = {"state": "WORKSPACE_BUSY"}
                publish("POLLING", last)
                if stop.wait(poll_seconds):
                    break
        except KeyboardInterrupt:
            pass
        except Exception as error:
            publish("FAILED", last, type(error).__name__)
            raise
        return publish("STOPPED", last)


def _positive(settings, key, default):
    value = settings.get(key, default)
    if type(value) is not int or value <= 0:
        raise RecoveryError(f"V51_ARCHIVE_POLICY_INVALID:{key}")
    return value


def _lag(epoch, journal, manifest, entries):
    checkpoints = [manifest["head"], *(state for _, state in entries)]
    water = None
    for path in epoch.archive.glob("receipt-*.json"):
        receipt = validate_seal(read_json(safe_path(path)), ARCHIVED)
        sequence = receipt["tip"]["sequence"]
        if (type(sequence) is not int or sequence not in range(len(checkpoints))
                or checkpoints[sequence] != receipt["tip"] or receipt["baseline_id"] != manifest["baseline_id"]
                or path.name != f"receipt-{sequence}.json"):
            raise RecoveryError("V51_WORKER_ARCHIVE_RECEIPT_INVALID")
        water = max(water or 0, sequence)
    count = len(entries) - (water or 0)
    oldest = datetime.fromisoformat(entries[water or 0][0]["created_at"]) if count else None
    return water, count, journal.execute(
        "SELECT coalesce(sum(length(payload)),0) FROM transactions WHERE state='COMMITTED' AND sequence>?",
        (water or 0,),
    ).fetchone()[0], oldest


class StorageArchiveCoordinator:
    def __init__(self, epoch, archive, rotation, execute):
        self.epoch = epoch
        self.execute = execute
        self.repository_lifecycle = None
        self.fingerprint_v2 = archive.get("fingerprint_v2", False)
        if type(self.fingerprint_v2) is not bool:
            raise RecoveryError("V52_FINGERPRINT_PROFILE_INVALID")
        self.archive = archive
        self.rotation = rotation
        self.max_count = _positive(archive, "max_unarchived_transactions", 100)
        self.max_bytes = _positive(archive, "max_unarchived_bytes", 268435456)
        self.max_age = _positive(archive, "max_unarchived_age_hours", 24) * 3600
        self.trigger_count = _positive(archive, "trigger_transactions", min(20, self.max_count))
        self.trigger_bytes = _positive(archive, "trigger_bytes", min(8 * 1024**2, self.max_bytes))
        self.trigger_age = _positive(archive, "trigger_age_seconds", min(900, self.max_age))
        if self.trigger_count > self.max_count or self.trigger_bytes > self.max_bytes or self.trigger_age > self.max_age:
            raise RecoveryError("V51_ARCHIVE_TRIGGER_EXCEEDS_HARD_LIMIT")
        retry = archive.get("retry_policy", {})
        if not isinstance(retry, dict):
            raise RecoveryError("V51_ARCHIVE_RETRY_POLICY_INVALID")
        self.max_attempts = _positive(retry, "max_attempts", 5)
        self.initial_delay = _positive(retry, "initial_backoff_seconds", 30)
        self.max_delay = _positive(retry, "max_backoff_seconds", 1800)
        if self.initial_delay > self.max_delay or self.max_attempts > 100:
            raise RecoveryError("V51_ARCHIVE_RETRY_POLICY_INVALID")
        self.state_file = epoch.root / "archive-worker.json"
        self.started = False
        self.release_assets = archive.get("release_local_assets", True)
        if type(self.release_assets) is not bool:
            raise RecoveryError("V51_ARCHIVE_RELEASE_POLICY_INVALID")
        self.replay_bytes = _positive(archive, "replay_workspace_bytes", 96 * 1024**2)

    def _refresh_epoch(self):
        active = self.epoch.reopen()
        self.epoch.generation, self.epoch.log, self.epoch.base, self.epoch.archive = (
            active.generation, active.log, active.base, active.archive)

    def _state(self):
        if not self.state_file.exists():
            return {}
        return validate_seal(read_json(safe_path(self.state_file)), STATE)

    def _publish(self, **report):
        return _replace_state(self.state_file, seal({"contract": STATE, **report}))

    def check_locked(self, journal, manifest, entries, *, extra_bytes=None):
        water, count, size, oldest = _lag(self.epoch, journal, manifest, entries)
        age = (datetime.now(timezone.utc) - oldest).total_seconds() if oldest else 0
        if (count >= self.max_count or size >= self.max_bytes or age >= self.max_age
                or (extra_bytes is not None and size + extra_bytes > self.max_bytes)):
            raise RecoveryError(f"V51_ARCHIVE_BACKLOG_BLOCKED:transactions={count},bytes={size},age_seconds={int(age)}")
        return water, count, size, age

    def before_write(self):
        self._refresh_epoch()

    def startup(self):
        if not self.started:
            self.started = True
            self._background(force=True)

    def after_write(self):
        self._background(force=False)

    def _background(self, *, force):
        try:
            self.tick(force=force)
        except Exception as error:
            # A post-commit archive error cannot turn a committed business write into a failure.
            log.warning("Storage V5.1 worker did not finish: %s", type(error).__name__)

    def _restore_proof(self, receipt_file, phase):
        from .storage_v51_lifecycle import release_worker_restore

        receipt = validate_seal(read_json(safe_path(receipt_file)), ARCHIVED)
        tip = receipt["tip"]
        root = self.epoch.scratch
        workspace = safe_path(root / f"worker-restore-{tip['epoch_id']}-{tip['sequence']}-{phase}", file=False)
        workspace.mkdir(exist_ok=True)
        proof = workspace / f"restore-proof-{tip['sequence']}.json"
        if not proof.exists():
            mode = {"fingerprint_v2": True} if self.fingerprint_v2 else {"with_fingerprints": True}
            self.execute("restore-archive", self.epoch.isolated_restore(workspace),
                         receipt=receipt_file, sequence=tip["sequence"], target="restore-worker.sqlite3",
                         replay_workspace_bytes=self.replay_bytes, **mode)
        release_worker_restore(root, workspace, workspace / "restore-worker.sqlite3", receipt, proof)
        return proof

    def _prepare_release(self, tip):
        receipt = safe_path(self.epoch.archive / f"receipt-{tip['sequence']}.json")
        proof = self._restore_proof(receipt, "before")
        task = seal({"contract": "STORAGE_V51_WORKER_RELEASE_V1", "tip": tip,
                     "receipt": receipt.relative_to(self.epoch.scratch).as_posix(),
                     "proof": proof.relative_to(self.epoch.scratch).as_posix()})
        write_immutable(self.epoch.root / "lifecycle-queue" / f"{tip['epoch_id']}-{tip['sequence']}.json", task)

    def _finish_releases(self, active):
        from .storage_v5_retention import _verified_cycle

        epoch = self.epoch
        root = epoch.scratch
        for job in sorted((epoch.root / "lifecycle-queue").glob("*.json")):
            done = job.with_suffix(".done")
            task = validate_seal(read_json(safe_path(job)), "STORAGE_V51_WORKER_RELEASE_V1")
            if done.exists():
                result = validate_seal(read_json(safe_path(done)), "STORAGE_V51_WORKER_RELEASE_DONE_V1")
                if result["task_hash"] != task["document_sha256"]:
                    raise RecoveryError("V51_WORKER_RELEASE_RECEIPT_MISMATCH")
                continue
            tip = task["tip"]
            if tip["epoch_id"] == active["epoch_id"]:
                continue
            with epoch_lock(epoch.lock):
                _, _, checkpoints = _verified_cycle(epoch, tip["epoch_id"])
            if checkpoints[-1] != tip:
                write_immutable(done, seal({"contract": "STORAGE_V51_WORKER_RELEASE_DONE_V1",
                                            "status": "SUPERSEDED", "task_hash": task["document_sha256"]}))
                continue
            receipt = safe_path(root / task["receipt"])
            proof = safe_path(root / task["proof"])
            if not receipt.is_relative_to(epoch.root) or not proof.is_relative_to(root):
                raise RecoveryError("V51_WORKER_RELEASE_SCOPE_MISMATCH")
            self.execute("journal-release-preview", epoch, epoch_id=tip["epoch_id"],
                         independent_restore_proof=proof)
            baseline = self.execute("release-local-baseline", epoch, prior_receipt=receipt,
                                    independent_restore_proof=proof)["receipt"]
            # Replace the released baseline with a disposable restore only after
            # cutover; the original journal remains until this new proof passes.
            journal_proof = self._restore_proof(receipt, "journal-before")
            preview = self.execute("journal-release-preview", epoch, epoch_id=tip["epoch_id"],
                                   independent_restore_proof=journal_proof)["receipt"]
            released = self.execute("release-local-journal", epoch, epoch_id=tip["epoch_id"],
                                    independent_restore_proof=journal_proof,
                                    preview_hash=preview["document_sha256"])["receipt"]
            after = self._restore_proof(receipt, "after")
            before_value = read_json(journal_proof)["restored"]
            after_value = read_json(after)["restored"]
            if before_value["head"] != after_value["head"] or before_value["fingerprints"] != after_value["fingerprints"]:
                raise RecoveryError("V51_WORKER_POST_RELEASE_RESTORE_MISMATCH")
            write_immutable(done, seal({"contract": "STORAGE_V51_WORKER_RELEASE_DONE_V1",
                                        "status": "PASS", "task_hash": task["document_sha256"],
                                        "baseline": baseline["document_sha256"], "journal": released["document_sha256"],
                                        "post_release_proof": read_json(after)["document_sha256"],
                                        "released_bytes": baseline["released_bytes"] + released["released_bytes"]}))

    def tick(self, *, force=False, reset_retry=False):
        from .storage_v5_cli import inspect_epoch

        epoch = self.epoch
        with epoch_lock(epoch.root / "archive-worker.lock"):
            self._refresh_epoch()
            status = inspect_epoch(epoch)
            if status["state"] == "PREPARED_RECONCILIATION_REQUIRED":
                with epoch.admission(peak=1024**2, final=1024**2), epoch_lock(epoch.lock):
                    with connection(epoch.database) as database, connection(epoch.log) as journal:
                        epoch.reconcile(database, journal)
                status = inspect_epoch(epoch)
            if status["state"] != "CURRENT":
                return self._publish(state="ARCHIVE_RECONCILIATION_REQUIRED", head=status["database_head"])
            tip = status["journal_tip"]
            state = self._state()
            now = datetime.now(timezone.utc).timestamp()
            age = status["oldest_unarchived_seconds"] or 0
            count = status["unarchived_transactions"]
            size = status["unarchived_bytes"]
            report = {"head": tip, "last_archived_sequence": status["last_archived_sequence"],
                      "unarchived_transactions": count, "unarchived_bytes": size,
                      "oldest_unarchived_seconds": int(age), "severity": self._severity(count, size, age)}
            pending = bool(count or status["last_archived_sequence"] is None)
            interrupted_prefixes = pending_prefix_sequences(epoch)
            rotation = self.execute("rotation-plan", epoch, **self.rotation)
            unfinished_release = self.release_assets and any(
                not path.with_suffix(".done").exists()
                and read_json(safe_path(path))["tip"]["epoch_id"] != tip["epoch_id"]
                for path in (epoch.root / "lifecycle-queue").glob("*.json"))
            if not pending and not interrupted_prefixes and not rotation["due"] and not unfinished_release:
                return self._after_archive(report) if self.repository_lifecycle else {**report, "state": "ARCHIVED"}
            due = force or bool(rotation["due"]) or count >= self.trigger_count or size >= self.trigger_bytes or age >= self.trigger_age
            if pending and not due:
                return {**report, "state": "PENDING_ARCHIVE"}
            same_job = (state.get("head", {}).get("epoch_id") == tip["epoch_id"]
                        and state.get("last_archived_sequence") == status["last_archived_sequence"])
            attempts = state.get("attempts", 0) if same_job and not reset_retry else 0
            if same_job and state.get("state") == "ARCHIVING":
                self._publish(**report, state="ARCHIVE_INTERRUPTED", attempts=attempts)
            if not reset_retry and same_job and (attempts >= self.max_attempts or now < state.get("retry_at", 0)):
                return {**report, "state": "RETRY_EXHAUSTED" if attempts >= self.max_attempts else "ARCHIVE_FAILED",
                        "attempts": attempts, "retry_at": state.get("retry_at")}
            attempts += 1
            self._publish(**report, state="ARCHIVING", attempts=attempts, started_at=now)
            try:
                if unfinished_release:
                    self._finish_releases(tip)
                for sequence in interrupted_prefixes:
                    repaired = self.execute("archive", epoch, finish_pending=True)["receipt"]
                    if repaired["status"] != "KOPIA_CONTENT_VERIFIED" or repaired["tip"]["sequence"] != sequence:
                        raise RecoveryError("V51_WORKER_ARCHIVE_INTERRUPTED_PREFIX_NOT_VERIFIED")
                if interrupted_prefixes:
                    status = inspect_epoch(epoch)
                    pending = bool(status["unarchived_transactions"] or status["last_archived_sequence"] is None)
                if pending:
                    result = self.execute("archive", epoch)
                    receipt = result["receipt"]
                    if receipt["status"] != "KOPIA_CONTENT_VERIFIED":
                        raise RecoveryError("V51_WORKER_ARCHIVE_NOT_VERIFIED")
                    self._publish(**{**report, "last_archived_sequence": receipt["tip"]["sequence"]},
                                  state="CONTENT_VERIFIED", attempts=attempts)
                status = inspect_epoch(epoch)
                count = status["unarchived_transactions"]
                size = status["unarchived_bytes"]
                age = status["oldest_unarchived_seconds"] or 0
                report.update(head=status["journal_tip"], last_archived_sequence=status["last_archived_sequence"],
                              unarchived_transactions=count, unarchived_bytes=size,
                              oldest_unarchived_seconds=age, severity=self._severity(count, size, age))
                if rotation["due"] and not status["unarchived_transactions"]:
                    tip = status["journal_tip"]
                    options = dict(self.rotation)
                    if self.fingerprint_v2:
                        options["fingerprint_v2"] = True
                    if "SCHEMA_MIGRATION" not in rotation["due"]:
                        for name in ("migration_plan", "migration_sha256", "target_schema_sha256", "migration_workspace_bytes"):
                            options.pop(name, None)
                    if self.release_assets:
                        self._prepare_release(tip)
                    try:
                        outcome = self.execute("rotate", epoch, expected_epoch_id=tip["epoch_id"], **options)
                    except BackendError as error:
                        if str(error) != "KOPIA_UPLOAD_LIMIT_EXCEEDED":
                            raise
                        outcome = self.execute("rotate", epoch, expected_epoch_id=tip["epoch_id"],
                                               allow_full_source_scan=True, **options)
                    self._refresh_epoch()
                    report["rotation"] = outcome["outcome"]
                    if self.release_assets:
                        self._finish_releases(outcome["receipt"]["next_head"])
                    report.update(head=outcome["receipt"]["next_head"], last_archived_sequence=0,
                                  unarchived_transactions=0, unarchived_bytes=0,
                                  oldest_unarchived_seconds=0, severity="NORMAL")
                state = "PENDING_ARCHIVE" if report["unarchived_transactions"] else "ARCHIVED"
                if state == "ARCHIVED" and self.repository_lifecycle:
                    return self._after_archive(report)
                return self._publish(**report, state=state, attempts=0)
            except Exception as error:
                delay = min(self.max_delay, self.initial_delay * 2**(attempts - 1))
                return self._publish(**report, state="ARCHIVE_FAILED", attempts=attempts,
                                     retry_at=now + delay, error_type=type(error).__name__,
                                     reason=str(error) if isinstance(error, (RecoveryError, BackendError, CapacityExceeded))
                                     else None)

    def _after_archive(self, report):
        try:
            retention = self.repository_lifecycle(self.epoch)
        except Exception as error:
            retention = {"state": "LIFECYCLE_FAILED", "error_type": type(error).__name__,
                         "reason": str(error) if isinstance(error, (RecoveryError, BackendError, CapacityExceeded))
                         else None}
        return self._publish(**report, state="ARCHIVED", attempts=0, repository_lifecycle=retention)

    def _severity(self, count, size, age):
        pressure = max(count / self.max_count, size / self.max_bytes, age / self.max_age)
        if pressure >= 1:
            return "BLOCKED"
        if pressure >= 0.8:
            return "SEVERE"
        if pressure >= 0.5:
            return "WARNING"
        return "NORMAL"


def configured_coordinator(epoch, settings):
    archive = settings.get("archive")
    if not isinstance(archive, dict) or type(archive.get("enabled", False)) is not bool:
        raise RecoveryError("V51_ARCHIVE_PROFILE_INVALID")
    if not archive.get("enabled", False):
        return None
    rotation = settings.get("rotation", {})
    if not isinstance(rotation, dict) or epoch.budget is None:
        raise RecoveryError("V51_ARCHIVE_REQUIRES_ISOLATED_BUDGET")
    for parameter in ("repository", "repository_id", "kopia_executable"):
        if not isinstance(archive.get(parameter), str) or not archive[parameter].strip():
            raise RecoveryError(f"V51_ARCHIVE_PROFILE_MISSING:{parameter}")
    repository = safe_path(Path(archive["repository"]), file=False)
    from .storage_v5_external_archive import configured_external_archive
    external = configured_external_archive(epoch, archive, repository)
    if external is None and (not repository.is_relative_to(epoch.scratch) or repository == epoch.scratch):
        raise RecoveryError("V51_ARCHIVE_REPOSITORY_OUTSIDE_SCOPE")
    lifecycle_profiles = (settings.get("maintenance"), settings.get("retention"))
    if external is not None and any(isinstance(profile, dict) and profile.get("enabled") is True
                                    for profile in lifecycle_profiles):
        raise RecoveryError("V5_EXTERNAL_ARCHIVE_REQUIRES_WRITES_ONLY_PROFILE")
    if (not repository.is_dir() or repository.is_relative_to(epoch.root) or epoch.root.is_relative_to(repository)
            or not re.fullmatch(r"[0-9a-f]{64}", archive["repository_id"])):
        raise RecoveryError("V51_ARCHIVE_REPOSITORY_IDENTITY_INVALID")
    safe_path(Path(archive["kopia_executable"]))
    if "password_file" in archive:
        if not isinstance(archive["password_file"], str):
            raise RecoveryError("V51_ARCHIVE_PASSWORD_FILE_INVALID")
        secret = safe_path(Path(archive["password_file"]))
        if not secret.is_relative_to(epoch.scratch) or secret.suffix.casefold() != ".dpapi":
            raise RecoveryError("V51_ARCHIVE_PASSWORD_FILE_INVALID")
    numeric = {"max_age_hours", "max_log_bytes", "max_transactions", "replay_seconds_per_transaction",
               "max_replay_seconds", "max_upload_bytes", "migration_workspace_bytes"}
    strings = {"migration_plan", "migration_sha256", "target_schema_sha256"}
    if any((key in numeric and (type(value) is not int or value <= 0))
           or (key in strings and (not isinstance(value, str) or not value))
           or key not in numeric | strings for key, value in rotation.items()):
        raise RecoveryError("V51_ROTATION_PROFILE_INVALID")
    from .storage_v52_worker import configure_lifecycle

    execute = _executor(archive, external=external)
    coordinator = StorageArchiveCoordinator(epoch, archive, rotation, execute)
    coordinator.repository_lifecycle = configure_lifecycle(epoch, settings, execute)
    return coordinator


def _executor(archive, *, external=None, production=None):
    def execute(action, epoch, **options):
        from ..cli import build_parser
        from .storage_v5_cli import run

        arguments = ["storage-v5", "--scope", str(epoch.scratch), "--limit-bytes", str(epoch.budget.limit),
                     action, "--workspace", str(epoch.root)]
        if action != "rotation-plan":
            arguments += ["--repository", archive["repository"], "--repository-id", archive["repository_id"],
                          "--kopia-executable", archive["kopia_executable"]]
        if action in {"rotation-plan", "rotate"}:
            options = {key: value for key, value in options.items()
                       if action == "rotate" or key not in {"max_upload_bytes", "migration_workspace_bytes"}}
        for key, value in options.items():
            flag = "--" + key.replace("_", "-")
            for element in value if isinstance(value, list) else [value]:
                arguments.append(flag)
                if element is not True:
                    arguments.append(str(element))
        try:
            parsed = build_parser().parse_args(arguments)
        except SystemExit as error:
            raise RecoveryError("V51_WORKER_ARGUMENTS_INVALID") from error
        epoch_override = {"epoch_override": epoch} if epoch.existing_database is not None else {}
        if production is not None:
            return run(parsed, epoch_override=epoch, production=production)
        if external is not None and action != "rotation-plan":
            epoch_override["external_archive"] = external
        if action == "rotation-plan" or "password_file" not in archive:
            return run(parsed, **epoch_override)
        from .kopia_private_credentials import local_password

        password = local_password(Path(archive["password_file"]), provider="filesystem")
        return run(parsed, credentials_override=BackendCredentials(password=password), **epoch_override)
    return execute
