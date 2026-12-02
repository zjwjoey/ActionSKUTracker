"""Read-only gate for starting the Storage V5.2 production cutover audit."""
from pathlib import Path
import json
from xml.etree import ElementTree

from .backup_sets import read_json, safe_path
from .storage_v5_capacity import TEN_GB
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
    summary_path = scope / "multi-cycle-summary.json"
    sample_path = scope / "capacity-samples.jsonl"
    observed_capacity = None
    if summary_path.is_file() and sample_path.is_file():
        summary = read_json(safe_path(summary_path))
        with safe_path(sample_path).open(encoding="utf-8") as stream:
            observed_capacity = max((json.loads(line)["charged_bytes"] for line in stream if line.strip()), default=None)
        if (summary["cycles"] != 30 or summary["transactions"] != 600 or summary["status"] != "PASS"
                or observed_capacity is None or observed_capacity > TEN_GB - 512 * 1024**2):
            defects.append("CAPACITY_EVIDENCE_NOT_ACCEPTED")
    else:
        defects.append("CAPACITY_SUMMARY_UNAVAILABLE")
    artifacts = {
        "independent_retained_point_evidence": sorted(str(path) for path in scope.glob("maintenance-*.json")),
        "independent_exact_index_evidence": sorted(str(path) for path in scope.glob("index-recovery-*/index-recovery.json")),
        "full_regression_evidence": sorted(str(path) for path in scope.glob("*full-regression*.xml")),
        "remote_ci_evidence": sorted(str(path) for path in scope.glob("*remote-ci*.json")),
    }
    for kind, files in artifacts.items():
        if not files:
            defects.append(f"MISSING_{kind.upper()}")
    for file in artifacts["independent_retained_point_evidence"]:
        data = read_json(safe_path(Path(file)))
        if data.get("status") == "PASS" and data.get("independently_restored_points"):
            break
    else:
        defects.append("RETAINED_POINT_RESTORE_PROOF_NOT_ACCEPTED")
    for file in artifacts["independent_exact_index_evidence"]:
        data = read_json(safe_path(Path(file)))
        if data.get("status") == "PASS" and len(data.get("segments", {})) >= 30 and data.get("exact_lookups", 0) >= 600:
            break
    else:
        defects.append("EXACT_INDEX_RESTORE_PROOF_NOT_ACCEPTED")
    for file in artifacts["full_regression_evidence"]:
        try:
            xml = ElementTree.parse(safe_path(Path(file)))
        except ElementTree.ParseError:
            continue
        results = list(xml.iter("testsuite"))
        if results and all(int(suite.attrib.get("failures", 0)) == int(suite.attrib.get("errors", 0)) == 0
                           for suite in results) and any(int(suite.attrib.get("tests", 0)) for suite in results):
            break
    else:
        defects.append("REGRESSION_EVIDENCE_NOT_ACCEPTED")
    for file in artifacts["remote_ci_evidence"]:
        report = read_json(safe_path(Path(file)))
        passed = {job["name"].casefold() for job in report.get("jobs", []) if job.get("conclusion") == "success"}
        if (report.get("conclusion") == "success" and any("windows" in name for name in passed)
                and any("ubuntu" in name for name in passed)):
            break
    else:
        defects.append("REMOTE_CI_EVIDENCE_NOT_ACCEPTED")
    return {"status": "BLOCKED" if defects else "PASS",
            "result": "EVIDENCE_INCOMPLETE" if defects else "EVIDENCE_READY_FOR_REVIEW",
            "mode": "READ_ONLY_CUTOVER_EVIDENCE_CHECK",
            "cycles": cycles, "transactions": transaction_count, "retention_evaluations": archived_policies,
            "defects": defects, "evidence_paths": artifacts, "observed_peak_charged_bytes": observed_capacity,
            "production_cutover_authorized": False}
