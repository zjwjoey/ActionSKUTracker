"""Read-only gate for starting the Storage V5.2 production cutover audit."""
from pathlib import Path

from .backup_sets import read_json, safe_path
from .storage_v5_epoch import RecoveryError


def inspect_cutover_evidence(scope: Path) -> dict:
    """Check isolated evidence. Production identities and credentials are outside this gate."""
    from .storage_v5_cli import verify_scope

    scope = verify_scope(scope)
    cycles, transaction_count, archived_policies, recorded_ids, defects = 0, 0, 0, set(), []
    for number in range(1, 31):
        cycle_file = scope / f"cycle-{number:02d}.json"
        if not cycle_file.is_file():
            break
        cycle = read_json(safe_path(cycle_file))
        before, after = cycle["previous"], cycle["active"]
        if (cycle["cycle"] != number or before["sequence"] != 20 or after["sequence"] != 0
                or before["epoch_id"] == after["epoch_id"] or before["database_id"] != after["database_id"]):
            defects.append(f"INVALID_HANDOFF_{number}")
            break
        for position in range(1, 21):
            file = scope / f"commit-{number:02d}-{position:02d}.json"
            state = read_json(safe_path(file))["head"]
            if (state["sequence"] != position or state["epoch_id"] != before["epoch_id"]
                    or state["database_id"] != before["database_id"] or state["tx_id"] in recorded_ids):
                raise RecoveryError("V52_CUTOVER_DUPLICATE_OR_UNBOUND_TRANSACTION")
            recorded_ids.add(state["tx_id"])
            transaction_count += 1
        policy_file = scope / f"retention-{number:02d}.json"
        if policy_file.is_file() and not read_json(safe_path(policy_file))["blockers"]:
            archived_policies += 1
        cycles += 1
    if cycles != 30 or transaction_count != 600:
        defects.append("PRESSURE_MATRIX_INCOMPLETE")
    if archived_policies != 30:
        defects.append("RETENTION_MATRIX_INCOMPLETE")
    if not (scope / "multi-cycle-summary.json").is_file():
        defects.append("CAPACITY_SUMMARY_UNAVAILABLE")
    # These separately assessed artifacts must be collected by the evaluator.
    # Presence alone does not authorize cutover or attest any production control.
    artifacts = {
        "independent_retained_point_evidence": sorted(str(path) for path in scope.glob("maintenance-*.json")),
        "independent_exact_index_evidence": sorted(str(path) for path in scope.glob("index-recovery-*/index-recovery.json")),
        "full_regression_evidence": sorted(str(path) for path in scope.glob("*full-regression*.xml")),
        "remote_ci_evidence": sorted(str(path) for path in scope.glob("*remote-ci*.json")),
    }
    for kind, files in artifacts.items():
        if not files:
            defects.append(f"MISSING_{kind.upper()}")
    return {"status": "BLOCKED" if defects else "PASS",
            "result": "EVIDENCE_INCOMPLETE" if defects else "EVIDENCE_READY_FOR_REVIEW",
            "mode": "READ_ONLY_CUTOVER_EVIDENCE_CHECK",
            "cycles": cycles, "transactions": transaction_count, "retention_evaluations": archived_policies,
            "defects": defects, "evidence_paths": artifacts,
            "production_cutover_authorized": False}
