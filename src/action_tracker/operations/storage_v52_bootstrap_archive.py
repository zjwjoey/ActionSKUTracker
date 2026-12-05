"""Prove the externally archived production baseline before opening the writer."""
from contextlib import contextmanager
from pathlib import Path
import re
from uuid import uuid4

from .backup_sets import digest, read_json, safe_path, seal, validate_seal, write_immutable
from .storage_foundation import read_database
from .storage_v51_lifecycle import release_worker_restore
from .storage_v52_activation import (
    ADOPTION, _ProductionBootstrapEpoch, _verify_adoption_authority, _verify_window,
    archive_client, read_pinned_grant,
)
from .storage_v5_archive import ARCHIVED, RESTORED, archive_epoch, restore_archived
from .storage_v5_changes import HEAD_TABLE
from .storage_v5_epoch import Epoch, RecoveryError, epoch_lock, head
from .storage_v5_external_archive import ArchiveBudget, admit_repository_snapshot
from .storage_v52_fingerprint import CONTRACT as FINGERPRINT_V2


READY = "ACTION_V52_PRODUCTION_ARCHIVE_READY_V1"
OVERHEAD = 192 * 1024**2
REPLAY = 32 * 1024**2


def _sealed(path, contract):
    if not path.is_file():
        raise RecoveryError(f"V52_PRODUCTION_RECOVERY_RECEIPT_REQUIRED:{path.name}")
    return validate_seal(read_json(safe_path(path)), contract)


def _adoption(paths, grant):
    intent = _sealed(paths.state / "production-adoption-intent.json", ADOPTION)
    baseline = _sealed(paths.state / "production-adoption-receipt.json", ADOPTION)
    expected = {"phase": "intent", "grant_sha256": grant["document_sha256"],
                "primary_file_identity": grant["primary_file_identity"],
                "database_id": grant["database_id"], "business_commit": grant["business_commit"],
                "repository_id": grant["repository_id"]}
    cursor = baseline["head"]
    if (any(intent.get(name) != value for name, value in expected.items())
            or baseline["phase"] != "baseline-ready"
            or baseline["intent_sha256"] != intent["document_sha256"]
            or baseline["legacy_tables_sha256"] != intent["legacy_tables_sha256"]
            or baseline["legacy_table_count"] != intent["legacy_table_count"]
            or cursor["database_id"] != grant["database_id"]
            or cursor["business_commit"] != grant["business_commit"] or cursor["sequence"] != 0):
        raise RecoveryError("V52_PRODUCTION_ADOPTION_RECEIPT_MISMATCH")
    return baseline


def _archive(paths, grant, baseline):
    receipt = _sealed(paths.state / "archive" / "receipt-0.json", ARCHIVED)
    if (receipt["status"] != "KOPIA_CONTENT_VERIFIED" or receipt["tip"] != baseline["head"]
            or receipt["baseline_id"] != baseline["baseline_id"]
            or receipt["baseline_sha256"] != baseline["baseline_sha256"]
            or receipt["repository_id"] != grant["repository_id"]):
        raise RecoveryError("V52_PRODUCTION_ARCHIVE_RECEIPT_MISMATCH")
    return receipt


def _restored_workspace(paths, baseline):
    identifier = baseline["head"]["epoch_id"]
    if not isinstance(identifier, str) or not re.fullmatch(r"[0-9a-f]{32}", identifier):
        raise RecoveryError("V52_PRODUCTION_RESTORE_EPOCH_INVALID")
    return safe_path(paths.state / f"worker-restore-activation-{identifier}", file=False)


def _verify_restore(proof, receipt, baseline):
    result = proof["restored"]
    fingerprints = result.get("fingerprints", {})
    tables = dict(fingerprints.get("tables", {}))
    recovery = tables.pop(HEAD_TABLE, {})
    tip = receipt["tip"]
    if (proof["receipt_sha256"] != receipt["document_sha256"]
            or proof["repository_id"] != receipt["repository_id"]
            or result.get("status") != "PASS" or result.get("integrity") != "PASS"
            or result.get("foreign_keys") != "PASS" or result["head"] != tip
            or not result.get("output_sha256")
            or fingerprints.get("fingerprint_contract_version") != FINGERPRINT_V2
            or fingerprints.get("sequence") != 0
            or fingerprints.get("epoch_id") != tip["epoch_id"]
            or fingerprints.get("database_id") != tip["database_id"]
            or fingerprints.get("commit_id") != tip["business_commit"]
            or fingerprints.get("schema_hash") != tip["schema_hash"]
            or recovery.get("row_count") != 1
            or digest(tables) != baseline["legacy_tables_sha256"]):
        raise RecoveryError("V52_PRODUCTION_INDEPENDENT_RESTORE_MISMATCH")


def _ready_receipt(baseline, receipt, proof):
    return seal({"contract": READY, "adoption_sha256": baseline["document_sha256"],
                 "archive_sha256": receipt["document_sha256"], "restore_sha256": proof["document_sha256"],
                 "head": baseline["head"], "repository_id": receipt["repository_id"]})


def read_verified_bootstrap(paths, grant):
    """Read the full persisted chain required for subsequent writer admission."""
    ready = _sealed(paths.state / "production-archive-ready.json", READY)
    baseline = _adoption(paths, grant)
    receipt = _archive(paths, grant, baseline)
    workspace = _restored_workspace(paths, baseline)
    proof = _sealed(workspace / "restore-proof-0.json", RESTORED)
    _verify_restore(proof, receipt, baseline)
    if ready != _ready_receipt(baseline, receipt, proof):
        raise RecoveryError("V52_PRODUCTION_ARCHIVE_READY_MISMATCH")
    return ready


@contextmanager
def _client_session(paths, grant, budget, *, readonly, reservation):
    from .storage_v5_cli import _cleanup_kopia_failure, _finish_kopia

    scope = budget.root
    workspace = scope / f"kopia-session-{uuid4().hex}"
    backend = archive_client(paths, grant, workspace, timeout_seconds=1800)
    with (budget.admit(peak=reservation, final=reservation) as lease,
          _cleanup_kopia_failure(backend, scope, workspace)):
        backend.connect(readonly=readonly)
        if backend.config.expected_repository_id != grant["repository_id"]:
            raise RecoveryError("V52_PRODUCTION_ARCHIVE_REPOSITORY_CHANGED")
        backend.snapshot_capacity_probe = lease.check
        yield backend, lease
        _finish_kopia(backend, scope, workspace, lease)


class _IndependentRestore(Epoch):
    def __init__(self, state, workspace, budget):
        self._configure_layout(state, workspace, budget=budget, transaction_reservation=REPLAY,
                               existing_database=None)


def _archive_budget(paths, grant):
    archive_limit = grant.get("archive_limit_bytes")
    if type(archive_limit) is not int or not 0 < archive_limit <= ArchiveBudget.maximum:
        raise RecoveryError("V52_PRODUCTION_ARCHIVE_BUDGET_REQUIRED")
    return ArchiveBudget(paths.repository, limit=archive_limit,
                         lock_path=paths.state / "external-archive-capacity.lock")


def bootstrap_and_prove_production_archive(root: Path):
    """Build, archive and restore the zero-sequence BASE in one guarded entry point."""
    from .storage_v52_activation import bootstrap_production_epoch

    paths, grant = read_pinned_grant(root)
    _archive_budget(paths, grant)
    adoption = bootstrap_production_epoch(root)
    return {"status": "PASS", "adoption": adoption, "recovery": prove_initial_production_archive(root)}


def prove_initial_production_archive(root: Path):
    """Archive and restore the verified zero-sequence BASE during the approved window."""
    paths, grant = read_pinned_grant(root)
    _verify_adoption_authority(paths, grant)
    external_budget = _archive_budget(paths, grant)
    ready_path = paths.state / "production-archive-ready.json"
    with epoch_lock(paths.state / "production-adoption.lock"):
        if ready_path.exists():
            return read_verified_bootstrap(paths, grant)
        baseline = _adoption(paths, grant)
        epoch = _ProductionBootstrapEpoch(paths)
        with read_database(epoch.database) as database:
            if head(database) != baseline["head"]:
                raise RecoveryError("V52_PRODUCTION_BASELINE_MOVED_BEFORE_ARCHIVE")
        if not (epoch.archive / "receipt-0.json").exists():
            with _client_session(paths, grant, epoch.budget, readonly=False,
                                 reservation=epoch.log.stat().st_size * 3 + OVERHEAD) as (backend, lease):
                backend.snapshot_admission = lambda client, size, limit: admit_repository_snapshot(
                    external_budget, client, size, limit)
                _verify_window(grant)
                archive_epoch(epoch, backend, upload_limit_bytes=epoch.base.stat().st_size + OVERHEAD,
                              failpoint=lambda _: lease.check())
        receipt = _archive(paths, grant, baseline)
        workspace = _restored_workspace(paths, baseline)
        workspace.mkdir(exist_ok=True)
        restore = _IndependentRestore(paths.state, workspace, epoch.budget)
        target = workspace / "restore-worker.sqlite3"
        proof_path = workspace / "restore-proof-0.json"
        if not proof_path.exists():
            remaining_base = 0 if target.exists() or restore.base.exists() else receipt["baseline_bytes"]
            reserve = remaining_base + receipt["journal_bytes"] * 3 + REPLAY + OVERHEAD
            with _client_session(paths, grant, epoch.budget, readonly=True,
                                 reservation=reserve) as (backend, lease):
                restore_archived(restore, backend, receipt, target, sequence=0, fingerprint_v2=True,
                                 max_target_bytes=receipt["baseline_bytes"] + REPLAY,
                                 failpoint=lambda _: lease.check())
        proof = _sealed(proof_path, RESTORED)
        _verify_restore(proof, receipt, baseline)
        release_worker_restore(paths.state, workspace, target, receipt, proof_path)
        _verify_window(grant)
        ready = _ready_receipt(baseline, receipt, proof)
        write_immutable(ready_path, ready)
        return ready
