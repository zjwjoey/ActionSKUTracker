"""Source-bound approved translations and integrity checks for the file release."""
from __future__ import annotations

import json
from pathlib import Path

from .. import state
from ..data_quality.master_gate import _coerce_optional_price
from ..data_quality.rules import PROMOTION_TEXT_COLUMNS, contains_html_markup, contains_ui_transport_text, promotion_text_is_contaminated
from ..excel.reader import read_event_history, read_price_history
from ..localization.provenance import coerce_field_provenance
from ..localization.release_gate import PROVENANCE_FIELDS
from ..services.hashing import localization_field_source_hash, localization_source_hash
from .file_pipeline import _digest, read_current


def bind_approved_translations(cfg: dict, records: tuple[dict, ...]) -> tuple[dict, ...]:
    """Retain only approvals that still match both source and actual target."""
    pinned = cfg["file_pipeline"].get("approved_localizations_sha256")
    if not pinned:
        return records
    approval_path = Path(cfg["project_root"]) / "config" / "file_approved_localizations.json"
    if approval_path.resolve() != approval_path or _digest(approval_path) != pinned:
        raise ValueError("FILE_LOCALIZATION_APPROVALS_HASH_MISMATCH")
    proof = json.loads(approval_path.read_text(encoding="utf-8"))
    if proof.get("contract") != "ACTION_FILE_LOCALIZATION_APPROVALS_V1" or not isinstance(proof.get("records"), dict):
        raise ValueError("FILE_LOCALIZATION_APPROVALS_INVALID")
    result = []
    for record in records:
        row = dict(record)
        approval = proof["records"].get(str(row["sku"]), {})
        if approval.get("zh_source_hash") == localization_source_hash(row):
            row["zh_source_hash"] = approval["zh_source_hash"]
        trusted = {}
        for field, canonical in PROVENANCE_FIELDS.items():
            evidence = (approval.get("fields") or {}).get(canonical)
            if not isinstance(evidence, dict) or "target" not in evidence:
                continue
            if str(evidence["target"] or "").strip() != str(row.get(field) or "").strip():
                continue
            try:
                expected = localization_field_source_hash(row, canonical)
            except ValueError:
                continue
            if evidence.get("source_hash") == expected:
                trusted[canonical] = {k: v for k, v in evidence.items() if k != "target"}
        row["zh_field_provenance"] = trusted
        result.append(row)
    return tuple(result)


def audit_file_master(cfg: dict, records: tuple[dict, ...], *, run_id: str) -> dict:
    """Apply formal Master data checks to the already proven file generation."""
    generation, _, manifest = read_current(cfg)
    if manifest["run_id"] != run_id:
        raise ValueError("FILE_RELEASE_SOURCE_CHANGED")
    issues = []
    for row in records:
        sku = row["sku"]
        current_ok, current = _coerce_optional_price(row.get("current_price"))
        original_ok, original = _coerce_optional_price(row.get("original_price"))
        if not current_ok or not original_ok or (current is not None and original is not None and original <= current):
            issues.append(f"INVALID_ORIGINAL_PRICE:{sku}")
        raw = str(row.get("raw_badges") or row.get("raw_tags") or "")
        if promotion_text_is_contaminated(raw, field_name="raw_badges", include_badges=True):
            issues.append(f"PROMOTION_FIELD_CONTAMINATION:{sku}")
        for field in PROMOTION_TEXT_COLUMNS:
            if promotion_text_is_contaminated(str(row.get(field) or ""), field_name=field):
                issues.append(f"PROMOTION_FIELD_CONTAMINATION:{sku}:{field}")
        for field in ("name_es", "cat1_es", "cat2_es", "spec_es", "desc_es", "details_es"):
            text = str(row.get(field) or "")
            if contains_html_markup(text):
                issues.append(f"HTML_CONTAMINATION:{sku}:{field}")
            if contains_ui_transport_text(text):
                issues.append(f"UI_TEXT_CONTAMINATION:{sku}:{field}")
        provenance = coerce_field_provenance(row.get("zh_field_provenance"))
        for canonical in PROVENANCE_FIELDS.values():
            metadata = provenance.get(canonical)
            if not metadata:
                issues.append(f"FIELD_PROVENANCE_MISSING:{sku}:{canonical}")
            elif not metadata.get("source_hash"):
                issues.append(f"SOURCE_HASH_MISSING:{sku}:{canonical}")
    known = set(state.load_known_skus(generation / "state")) | {str(row["sku"]) for row in records}
    master = generation / "Action_Master.xlsx"
    for history, code in ((read_price_history(master), "ORPHAN_FORMAL_PRICE_HISTORY"),
                          (read_event_history(master), "ORPHAN_FORMAL_EVENT_HISTORY")):
        for row in history:
            sku = str(row.get("SKU") or "").strip()
            if sku not in known:
                issues.append(f"{code}:{sku}")
    return {"release_ready": not issues, "status": "PASS" if not issues else "FAIL",
            "commit_id": run_id, "records_checked": len(records),
            "issues": list(dict.fromkeys(issues))}
