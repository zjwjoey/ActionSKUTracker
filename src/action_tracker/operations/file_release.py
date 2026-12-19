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
from .file_delta import base_dir, master_source
from .file_pipeline import _APPROVALS_FILE, _digest, _json, read_current


def bind_approved_translations(cfg: dict, records: tuple[dict, ...], *, generation: Path | None = None) -> tuple[dict, ...]:
    """Retain only approvals that still match both source and actual target."""
    pinned = cfg["file_pipeline"].get("approved_localizations_sha256")
    revised = generation / _APPROVALS_FILE if generation is not None else None
    additions = _json(revised)["records"] if revised is not None and revised.is_file() else {}
    if not pinned and not additions:
        return records
    baseline = {}
    if pinned:
        approval_path = Path(cfg["project_root"]) / "config" / "file_approved_localizations.json"
        if approval_path.resolve() != approval_path or _digest(approval_path) != pinned:
            raise ValueError("FILE_LOCALIZATION_APPROVALS_HASH_MISMATCH")
        proof = json.loads(approval_path.read_text(encoding="utf-8"))
        if proof.get("contract") != "ACTION_FILE_LOCALIZATION_APPROVALS_V1" or not isinstance(proof.get("records"), dict):
            raise ValueError("FILE_LOCALIZATION_APPROVALS_INVALID")
        baseline = proof["records"]
    result = []
    for record in records:
        row = dict(record)
        approval = baseline.get(str(row["sku"]), {})
        revised_approval = additions.get(str(row["sku"]), {})
        aggregate = localization_source_hash(row)
        if aggregate in (approval.get("zh_source_hash"), revised_approval.get("zh_source_hash")):
            row["zh_source_hash"] = aggregate
        trusted = {}
        for field, canonical in PROVENANCE_FIELDS.items():
            evidence = (revised_approval.get("fields") or {}).get(canonical, (approval.get("fields") or {}).get(canonical))
            if not isinstance(evidence, dict) or "target" not in evidence:
                continue
            if str(evidence["target"] or "").strip() != str(row.get(field) or "").strip():
                continue
            try:
                expected = localization_field_source_hash(row, canonical)
            except ValueError:
                continue
            if evidence.get("source_hash") == expected:
                if "semantic_review" in evidence:
                    from .file_localization import semantic_review_matches
                    if not semantic_review_matches(evidence["semantic_review"], row, str(row["sku"]),
                                                   canonical, row.get(field), evidence.get("approved_by")):
                        continue
                trusted[canonical] = {**{k: v for k, v in evidence.items() if k != "target"}, "value": row.get(field)}
        row["zh_field_provenance"] = trusted
        result.append(row)
    return tuple(result)


def verified_historical_skus(db, catalog):
    """History alone cannot establish identity. Require sealed and stored identity and dates."""
    from datetime import date

    result = set()
    for sku, first, last in db.execute(
        """SELECT p.official_sku,s.first_seen,s.last_seen
           FROM products p JOIN sku_state s USING(official_sku)
           WHERE s.status='HISTORICAL' AND s.last_seen_run IS NULL"""
    ):
        fact = catalog.get(sku)
        if (not fact or fact.get("identity_type") != "OFFICIAL_SKU"
                or fact.get("sku") != sku or not sku.isascii() or not sku.isdigit()
                or not first or not last or fact.get("first_seen") != first
                or fact.get("last_seen") != last):
            continue
        try:
            if date.fromisoformat(first).isoformat() == first and date.fromisoformat(last).isoformat() == last and first <= last:
                result.add(sku)
        except ValueError:
            continue
    return result


def _unchanged_off_list_approval(sku, approvals, inherited):
    return (sku in inherited and sku in approvals
            and json.dumps(approvals[sku], sort_keys=True) == json.dumps(inherited[sku], sort_keys=True))


def proxy_risk_issues(cfg, generation, manifest):
    """Check already-applied proxy changes against the sealed daily baseline at release."""
    from ..excel.reader import load_current
    from ..localization.contracts import CANONICAL_TO_ZH
    from .file_localization import owner_review_reason, semantic_review_matches
    from .file_pipeline import read_generation

    if _APPROVALS_FILE not in manifest["files"] or generation.name == manifest["run_id"]:
        return []
    approvals = _json(generation / _APPROVALS_FILE)["records"]
    changes = [(sku, field, entry) for sku, row in approvals.items()
               for field, entry in row["fields"].items()
               if entry.get("approval_mode") == "OWNER_AUTHORIZED_PROXY"]
    if not changes:
        return []
    daily = generation.parent / manifest["run_id"]
    base, _, proof = read_generation(cfg, {
        "contract": manifest["contract"], "run_id": manifest["run_id"],
        "manifest_sha256": _digest(daily / "commit.json"),
    })
    if proof["snapshot_files"] != manifest["snapshot_files"]:
        raise ValueError("FILE_LOCALIZATION_DAILY_EVIDENCE_CHANGED")
    original = load_current(master_source(base, proof))
    inherited = (_json(base / _APPROVALS_FILE)["records"]
                 if _APPROVALS_FILE in proof["files"] else {})
    issues = []
    for sku, field, entry in changes:
        if sku not in original:
            # Daily ledgers retain history. No off-list record can be added or
            # edited by a translation revision, even when its SKU is absent.
            if not _unchanged_off_list_approval(sku, approvals, inherited):
                issues.append(f"OFF_LIST_APPROVAL_CHANGED:{sku}:{field}")
            continue
        reason = owner_review_reason(field, original[sku].get(CANONICAL_TO_ZH[field]), entry["target"])
        if reason or "semantic_review" in entry:
            if not semantic_review_matches(entry.get("semantic_review"), original[sku], sku, field,
                                           entry["target"], entry.get("approved_by")):
                issues.append(f"SEMANTIC_REVIEW_REQUIRED:{sku}:{field}:{reason or 'CONTEXT'}")
    return issues


def audit_file_master(cfg: dict, records: tuple[dict, ...], *, run_id: str, source_commit_id: str) -> dict:
    """Apply formal Master data checks to the already proven file generation."""
    generation, _, manifest = read_current(cfg)
    if manifest["run_id"] != run_id or manifest.get("generation_id", run_id) != source_commit_id:
        raise ValueError("FILE_RELEASE_SOURCE_CHANGED")
    issues = proxy_risk_issues(cfg, generation, manifest)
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
    known = set(state.load_known_skus(base_dir(generation, manifest) / "state")) | {str(row["sku"]) for row in records}
    master = master_source(generation, manifest)
    if cfg["file_pipeline"].get("lite_database") is True:
        from ..lite import store
        from ..excel.reader import load_long_term_official
        catalog = load_long_term_official(master)
        with store.reading(cfg, generation) as db:
            known.update(verified_historical_skus(db, catalog))
    for history, code in ((read_price_history(master), "ORPHAN_FORMAL_PRICE_HISTORY"),
                          (read_event_history(master), "ORPHAN_FORMAL_EVENT_HISTORY")):
        for row in history:
            sku = str(row.get("SKU") or "").strip()
            if sku not in known:
                issues.append(f"{code}:{sku}")
    return {"release_ready": not issues, "status": "PASS" if not issues else "FAIL",
            "commit_id": source_commit_id, "records_checked": len(records),
            "issues": list(dict.fromkeys(issues))}
