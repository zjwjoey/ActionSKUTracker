"""Opt-in V5.2 retention and maintenance steps for the existing archive worker."""
from datetime import datetime, timezone
from pathlib import Path

from .backup_sets import read_json, safe_path, validate_seal
from .storage_v5_epoch import RecoveryError


def configure_lifecycle(epoch, settings, execute):
    retention = settings.get("retention", {})
    maintenance = settings.get("maintenance", {})
    for section, keys in ((retention, ("enabled", "auto_retire")), (maintenance, ("enabled", "auto_run"))):
        if not isinstance(section, dict) or any(type(section.get(key, False)) is not bool for key in keys):
            raise RecoveryError("V52_LIFECYCLE_PROFILE_INVALID")
        if section.get(keys[1]) and not section.get(keys[0]):
            raise RecoveryError("V52_LIFECYCLE_AUTO_REQUIRES_ENABLED")
    if maintenance.get("enabled") and not retention.get("enabled"):
        raise RecoveryError("V52_MAINTENANCE_REQUIRES_RETENTION_ENABLED")
    if not retention.get("enabled"):
        return None
    if settings.get("mode") != "isolated-candidate":
        raise RecoveryError("V52_LIFECYCLE_REQUIRES_ISOLATED_CANDIDATE")
    protections = ("preserve_operation_index", "preserve_schema_boundaries", "require_clearance")
    if any(retention.get(key, True) is not True for key in protections):
        raise RecoveryError("V52_RETENTION_PROTECTIONS_REQUIRED")
    if any(maintenance.get(key, True) is not True for key in ("require_verified_retention", "require_capacity_admission")):
        raise RecoveryError("V52_MAINTENANCE_PROTECTIONS_REQUIRED")
    counts = {f"keep_{key}": retention.get(f"keep_{key}", default)
              for key, default in (("daily", 7), ("weekly", 4), ("monthly", 12))}
    interval = maintenance.get("min_interval_hours", 168)
    if any(type(value) is not int or value < 1 for value in (*counts.values(), interval)):
        raise RecoveryError("V52_LIFECYCLE_NUMERIC_PROFILE_INVALID")
    configured_proofs = retention.get("restore_proofs", [])
    if not isinstance(configured_proofs, list) or any(not isinstance(path, str) for path in configured_proofs):
        raise RecoveryError("V52_LIFECYCLE_RESTORE_PROOF_LIST_INVALID")
    proof_files = [safe_path(Path(path)) for path in configured_proofs]
    if any(not path.is_relative_to(epoch.scratch) or path.is_relative_to(epoch.root) for path in proof_files):
        raise RecoveryError("V52_RETENTION_RESTORE_PROOF_NOT_INDEPENDENT")
    def tick(selected):
        worker_proofs = selected.scratch.glob("worker-restore-*/restore-proof-*.json")
        options = {**counts, "restore_proof": sorted(set(proof_files).union(worker_proofs))}
        retention_root = selected.root / "retention-v52"
        interrupted = sorted({path.parent for path in retention_root.glob("*/intent-*.json")
                              if not (path.parent / "complete.json").is_file()})
        if interrupted:
            if not retention.get("auto_retire") or len(interrupted) != 1:
                return {"state": "RETIREMENT_RESUME_REQUIRED", "plans": [path.name for path in interrupted]}
            execute("retire", selected, repository_wide=True,
                    clearance=interrupted[0] / "clearance.json", **options)
        plan = execute("retention-preview", selected, repository_wide=True, **options)
        report = {"state": "PREVIEWED", "preview_sha256": plan["document_sha256"], **plan["counts"]}
        if plan["blockers"]:
            return {**report, "state": "RETENTION_BLOCKED", "blockers": plan["blockers"]}
        if plan["candidate_ids"]:
            clearance = selected.root / "retention-v52" / plan["document_sha256"] / "clearance.json"
            if not retention.get("auto_retire") or not clearance.is_file():
                return {**report, "state": "AWAITING_CLEARANCE"}
            retired = execute("retire", selected, repository_wide=True, clearance=clearance, **options)
            report.update(state="RETIRED", retirement_sha256=retired["document_sha256"],
                          retired_snapshots=len(retired["retired_snapshot_ids"]))
        if maintenance.get("auto_run"):
            attempts = list((selected.root / "maintenance-v52").glob("*/receipt.json"))
            previous_runs = []
            for path in attempts:
                receipt = validate_seal(read_json(safe_path(path)), "STORAGE_V52_MAINTENANCE_RECEIPT_V1")
                if receipt["repository_id"] != settings["archive"]["repository_id"]:
                    raise RecoveryError("V52_MAINTENANCE_PREVIOUS_RECEIPT_WRONG_REPOSITORY")
                previous_runs.append(datetime.fromisoformat(receipt["finished_at"]))
            age = (datetime.now(timezone.utc) - max(previous_runs)).total_seconds() if previous_runs else None
            if age is None or age >= interval * 3600:
                receipt = execute("maintenance", selected, lifecycle_v52=True, **options)
                report.update(state="MAINTAINED", maintenance_sha256=receipt["document_sha256"])
        return report

    return tick
