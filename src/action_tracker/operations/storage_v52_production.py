"""Bind production business writes and archival work to a verified deployment."""
from pathlib import Path
import re

from ..config import load_settings
from .backup_sets import safe_path
from .storage_foundation import read_database
from .storage_v5_capacity import Budget
from .storage_v5_epoch import Epoch, RecoveryError, head
from .storage_v5_external_archive import admit_repository_snapshot
from .storage_v51_worker import StorageArchiveCoordinator, _executor
from .storage_v52_activation import (
    _verify_primary_file, archive_client, read_pinned_grant, verify_production_authority,
)
from .storage_v52_bootstrap_archive import _archive_budget, read_verified_bootstrap


WORKER_ACTIONS = {
    "archive", "rotation-plan", "rotate", "restore-archive", "restore-operation-index",
    "journal-release-preview", "release-local-journal", "release-local-baseline",
}
WORKER_RESTORE = re.compile(r"worker-restore-[0-9a-f]{32}-[0-9]+-(before|journal-before|after)\Z")
ARCHIVE_POLICIES = {
    "enabled", "max_unarchived_transactions", "max_unarchived_bytes", "max_unarchived_age_hours",
    "trigger_transactions", "trigger_bytes", "trigger_age_seconds", "retry_policy", "replay_workspace_bytes",
}
ROTATION_POLICIES = {
    "max_age_hours", "max_log_bytes", "max_transactions", "max_replay_seconds",
    "replay_seconds_per_transaction", "max_upload_bytes",
}


class ProductionArchiveBinding:
    def __init__(self, paths, grant, ready, *, approved_paths=None):
        self.paths = paths
        self.grant = grant
        self.ready = ready
        self.local_budget = Budget(paths.primary.parent)
        self.archive_budget = _archive_budget(paths, grant)
        self.approved_paths = {key: value for key, value in (approved_paths or {}).items() if key != "temp"}

    def verify_current_deployment(self):
        paths, grant = read_pinned_grant(self.paths.root)
        if paths != self.paths or grant != self.grant:
            raise RecoveryError("V52_PRODUCTION_RUNTIME_DEPLOYMENT_CHANGED")
        _verify_primary_file(paths, grant)
        if read_verified_bootstrap(paths, grant) != self.ready:
            raise RecoveryError("V52_PRODUCTION_RUNTIME_RECOVERY_CHANGED")

    def verify(self, scope, repository, repository_id):
        if (scope != self.local_budget.root or repository != self.paths.repository
                or repository_id != self.grant["repository_id"]):
            raise RecoveryError("V52_PRODUCTION_ARCHIVE_BINDING_MISMATCH")
        return self.archive_budget

    def admit_snapshot(self, backend, source_bytes, upload_limit_bytes):
        budget = self.verify(self.local_budget.root, Path(backend.config.repository_path),
                             backend.config.expected_repository_id)
        return admit_repository_snapshot(budget, backend, source_bytes, upload_limit_bytes)

    def client(self, workspace, *, timeout_seconds):
        return archive_client(self.paths, self.grant, workspace, timeout_seconds=timeout_seconds)

    def worker_epoch(self, args, epoch):
        if (not isinstance(epoch, ProductionEpoch) or epoch.binding is not self
                or args.v5_action not in WORKER_ACTIONS
                or safe_path(args.scope, file=False) != epoch.scratch
                or safe_path(args.workspace, file=False) != epoch.root
                or args.limit_bytes != self.local_budget.limit):
            raise RecoveryError("V52_PRODUCTION_WORKER_ACTION_NOT_AUTHORIZED")
        is_restore = args.v5_action == "restore-archive"
        if is_restore != (epoch.restore_workspace is not None):
            raise RecoveryError("V52_PRODUCTION_WORKER_RESTORE_SCOPE_INVALID")
        if args.v5_action != "rotation-plan" and (
                safe_path(args.kopia_executable) != safe_path(Path(self.grant["kopia_executable"]))):
            raise RecoveryError("V52_PRODUCTION_KOPIA_EXECUTABLE_MISMATCH")
        self.verify_current_deployment()
        return epoch.reopen()


class ProductionEpoch(Epoch):
    def __init__(self, binding, *, restore_workspace=None):
        self.binding = binding
        paths = binding.paths
        if restore_workspace is not None and (
                restore_workspace.parent != paths.primary.parent
                or not WORKER_RESTORE.fullmatch(restore_workspace.name)):
            raise RecoveryError("V52_PRODUCTION_WORKER_RESTORE_SCOPE_INVALID")
        self.restore_workspace = restore_workspace
        self._configure_layout(paths.primary.parent, restore_workspace or paths.state,
                               budget=binding.local_budget, transaction_reservation=64 * 1024**2,
                               existing_database=paths.primary if restore_workspace is None else None)

    def reopen(self):
        return ProductionEpoch(self.binding, restore_workspace=self.restore_workspace)

    def isolated_restore(self, workspace):
        return ProductionEpoch(self.binding, restore_workspace=workspace)

    def transaction(self, **kwargs):
        if self.restore_workspace is not None or self.coordinator is None:
            raise RecoveryError("V52_PRODUCTION_WRITER_ARCHIVE_COORDINATOR_REQUIRED")
        self.binding.verify_current_deployment()
        return super().transaction(**kwargs)


def _policies(cfg, binding):
    settings = cfg["storage_v5"]
    if set(settings) - {"enabled", "mode", "archive", "rotation", "retention", "maintenance"}:
        raise RecoveryError("V52_PRODUCTION_STORAGE_SETTINGS_INVALID")
    for section, flag in (("retention", "auto_retire"), ("maintenance", "auto_run")):
        profile = settings.get(section, {})
        if (not isinstance(profile, dict) or set(profile) - {"enabled", flag}
                or any(value is not False for value in profile.values())):
            raise RecoveryError("V52_PRODUCTION_AUTOMATIC_HISTORY_MAINTENANCE_DISABLED")
    archive = settings.get("archive")
    rotation = settings.get("rotation", {})
    if (not isinstance(archive, dict) or archive.get("enabled") is not True
            or set(archive) - ARCHIVE_POLICIES or not isinstance(rotation, dict)
            or any(key not in ROTATION_POLICIES or type(value) is not int or value <= 0
                   for key, value in rotation.items())):
        raise RecoveryError("V52_PRODUCTION_ARCHIVE_POLICY_INVALID")
    return {**archive, "fingerprint_v2": True, "release_local_assets": True,
            "repository": str(binding.paths.repository), "repository_id": binding.grant["repository_id"],
            "kopia_executable": binding.grant["kopia_executable"]}, rotation


def open_production_epoch(cfg, database):
    policy = cfg.get("storage_v5")
    if not isinstance(policy, dict) or policy.get("mode") != "production" or policy.get("enabled") is not True:
        raise RecoveryError("V52_PRODUCTION_STORAGE_PROFILE_NOT_ENABLED")
    paths, grant = read_pinned_grant(Path(cfg["project_root"]))
    if safe_path(database) != paths.primary:
        raise RecoveryError("V52_PRODUCTION_RUNTIME_DATABASE_MISMATCH")
    ready = read_verified_bootstrap(paths, grant)
    verify_production_authority(paths, grant)
    if cfg != load_settings(project_root_override=paths.root):
        raise RecoveryError("V52_PRODUCTION_RUNTIME_CONFIG_OVERRIDE_FORBIDDEN")
    binding = ProductionArchiveBinding(paths, grant, ready, approved_paths=cfg.get("paths"))
    archive, rotation = _policies(cfg, binding)
    epoch = ProductionEpoch(binding)
    with read_database(epoch.database) as source:
        source.execute("BEGIN")
        current = head(source)
        if (current["database_id"] != ready["head"]["database_id"]
                or current["schema_hash"] != ready["head"]["schema_hash"]):
            raise RecoveryError("V52_PRODUCTION_RUNTIME_HEAD_BINDING_MISMATCH")
    epoch.coordinator = StorageArchiveCoordinator(
        epoch, archive, rotation, _executor(archive, production=binding))
    return epoch
