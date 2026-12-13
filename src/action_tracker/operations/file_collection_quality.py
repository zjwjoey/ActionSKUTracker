"""Run the existing historical collection gate on portable, committed evidence."""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

from ..data_quality.collection import build_collection_metrics, evaluate_collection, load_collection_thresholds
from .file_pipeline import _digest, _json


def review_collection(cfg: dict, report: dict, *, prior_metrics=()):
    cutoff = date.fromisoformat(report["run_date"]) - timedelta(days=30)
    state = cfg["file_pipeline"]
    source = Path(cfg["project_root"]) / "config" / "file_collection_history.json"
    pin = state.get("collection_history_sha256")
    seeded = []
    if pin:
        if source.resolve() != source or _digest(source) != pin:
            raise ValueError("FILE_COLLECTION_HISTORY_HASH_MISMATCH")
        proof = _json(source)
        if proof.get("contract") != "ACTION_FILE_COLLECTION_HISTORY_V1" or not isinstance(proof.get("rows"), list):
            raise ValueError("FILE_COLLECTION_HISTORY_INVALID")
        seeded = proof["rows"]
    run_id = report["run_id"]
    retained = [rec for rec in (*seeded, *prior_metrics)
                if str(rec.get("observation_date") or "") >= cutoff.isoformat() and rec.get("run_id") != run_id]
    path = Path(cfg["project_root"]) / "config" / "data_quality.yaml"
    result = evaluate_collection(run_id, build_collection_metrics(run_id, report), history=retained,
                                 config=load_collection_thresholds(path), observation_date=report["run_date"])
    eligibility = (
        str(report.get("qa_state") or "").upper() in {"PASS", "PASS_PRESENCE_ONLY"}
        and result.baseline_eligible
        and not any(not isinstance(issue, dict) or issue.get("level") in {"FIELD_REVIEW", "HARD_BLOCK"}
                    for issue in report.get("qa_issues") or [])
    )
    recent = [rec for rec in prior_metrics if str(rec.get("observation_date") or "") >= cutoff.isoformat()]
    recent.extend(m.as_dict() for m in result.metrics)
    recent.append({"run_id": run_id, "observation_date": report["run_date"],
                   "metric_name": "__collection_state", "metric_scope": result.state,
                   "evidence": {"qa_state": report.get("qa_state"), "baseline_eligible": eligibility}})
    return result, recent
