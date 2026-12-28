"""Apply signed-off display decisions only to verified Lite export records."""
import hashlib
import json
from datetime import datetime, timezone, timedelta
from pathlib import Path

from .difference_whitelist import conflict_tracking_from_config, pending_conflict_report, value_hash
from ..localization.release_gate import PROVENANCE_FIELDS
from ..services.hashing import localization_field_source_hash, localization_source_hash


def load_review(cfg):
    opt = cfg["file_pipeline"]["delivery_review"]
    data = (Path(cfg["project_root"]) / opt["path"]).read_bytes()
    if hashlib.sha256(data).hexdigest() != opt["sha256"]:
        raise ValueError("DELIVERY_REVIEW_HASH_MISMATCH")
    review = json.loads(data)
    start, end = (datetime.fromisoformat(review[k]) for k in ("approved_at", "expires_at"))
    if (review["contract"] != "LITE_DISPLAY_REVIEW_V1" or not review["approved_by"].strip()
            or not start <= datetime.now(timezone.utc) < end <= start + timedelta(days=90)):
        raise ValueError("DELIVERY_REVIEW_INVALID_OR_EXPIRED")
    return review


def project(cfg, records, originals):
    """Never promote a pending product fact or write translated values to the store."""
    from ..operations import file_localization as fl
    review = load_review(cfg)
    registry = conflict_tracking_from_config(cfg)
    if not registry:
        raise ValueError("DELIVERY_TRACKING_REQUIRED")
    observed = pending_conflict_report(registry, originals.values())["entries"]
    active = {(x["sku"], x["field"]): x["entry_id"] if not x["requires_recheck"] else None
              for x in observed}
    engine = fl.LocalizationEngine(knowledge=fl.KnowledgeLoader(Path(cfg["paths"]["dictionary_baseline"])).load())
    keyed = {r["sku"]:r for r in records}
    seen = set()
    for item in review["fields"]:
        sku, key, text = item["sku"], item["field"], item["target"]
        f = PROVENANCE_FIELDS[key]
        if (sku, key) in seen or not item["reason"].strip():
            raise ValueError("DELIVERY_DUPLICATE_OR_REASON_MISSING")
        seen.add((sku, key))
        if sku not in keyed:
            continue
        r, raw = keyed[sku], originals[sku]
        source = fl.CANONICAL_TO_SOURCE[f]
        if (item["context"] != localization_source_hash(raw)
                or item["source"] != localization_field_source_hash(raw, f)
                or item["before"] != value_hash(raw.get(key))
                or item["after"] != value_hash(text) or r.get(key)
                or f in r.get("zh_field_provenance", {}) or raw["sku"] != sku):
            raise ValueError(f"DELIVERY_RECHECK:{sku}:{key}")
        kind = item["kind"]
        if kind == "SOURCE_ABSENT":
            if ((sku, key) in active or (key != "desc_zh" and (sku, key) != ("2573999", "spec_zh")) or text is not None or raw.get(source) or raw.get(key)):
                raise ValueError("DELIVERY_ABSENCE_INVALID")
        else:
            if kind == "TRACKED":
                if not item.get("id") or active.get((sku,key)) != item["id"]:
                    raise ValueError(f"DELIVERY_CONFLICT_CHANGED:{sku}:{key}")
            elif kind != "TRANSLATION" or (sku,key) in active:
                raise ValueError("DELIVERY_DECISION_INVALID")
            if not raw.get(source) or not text.strip() or text.lstrip().startswith("="):
                raise ValueError("DELIVERY_EMPTY_OR_UNSAFE")
            qa_row = raw
            if item.get("invalid_state"):
                # Only the reviewed invalid enum is excluded from attribute translation.
                parts = raw[source].split("; ")
                if (key != "details_zh" or kind != "TRACKED" or parts.count("Sustancia: Válido") != 1
                        or any(t in text for t in ("形态", "凝胶", "液体", "有效"))):
                    raise ValueError("DELIVERY_ENUM_INVALID")
                qa_row = {**raw, source: "; ".join(p for p in parts if p != "Sustancia: Válido")}
            if not fl.field_qa(engine, qa_row, f, text)["overall_ready"]:
                raise ValueError(f"DELIVERY_QA_FAILED:{sku}:{key}")
        approved_by, approved_at = review["approved_by"], review["approved_at"]
        if "absence_approval" in item:
            evidence = item["absence_approval"]
            stamp = datetime.fromisoformat(evidence["approved_at"])
            if (sku != "2573999" or key not in {"spec_zh", "desc_zh"} or kind != "SOURCE_ABSENT"
                    or not evidence["approved_by"].startswith("agent:")
                    or not evidence["evidence_url"].startswith("https://www.action.com/es-es/p/2573999/")
                    or stamp.utcoffset() is None or stamp > datetime.now(timezone.utc)):
                raise ValueError("DELIVERY_ABSENCE_APPROVAL_INVALID")
            approved_by, approved_at = evidence["approved_by"], evidence["approved_at"]
        r[key] = text
        r["zh_field_provenance"][f] = dict(value=text, source_hash=item["source"],
            review_status="APPROVED_SOURCE_ABSENT" if text is None else "APPROVED",
            approved_by=approved_by, approved_at=approved_at,
            freshness_status="CURRENT", source="DISPLAY_REVIEW_ONLY", tracking_id=item.get("id"))
        r.setdefault("delivery_reviews", []).append(item)
    for sku in {sku for sku, _ in seen} & keyed.keys():
        r = keyed[sku]
        if all(r["zh_field_provenance"].get(f, {}).get("source_hash") == localization_field_source_hash(r, f)
               for f in PROVENANCE_FIELDS.values()):
            r["zh_source_hash"] = localization_source_hash(r)
    for item in review["prices"]:
        r = keyed.get(item["sku"])
        if r is None:
            continue
        if (r["current_price"] != item["current"] or r["original_price"] != item["original"]
                or not 0 < item["original"] <= item["current"] or r.get("discount")
                or item["context"] != localization_source_hash(r)):
            raise ValueError("DELIVERY_PRICE_RECHECK")
        r["reviewed_original_price"] = r["original_price"]
        r["original_price"] = None
    for item in review["enums"]:
        r = keyed.get(item["sku"])
        if r is not None:
            from ..localization.contracts import SourceFacts
            from ..localization.research_qa import segment_review
            scoped = segment_review(SourceFacts.from_record(r), "details", r["details_zh"])
            if scoped and scoped[0]["kind"] == "SOURCE_ENUM":
                evidence = r["zh_field_provenance"]["details"]
                if (evidence.get("pending_attribute") != scoped[0]
                        or item["target"] != value_hash(scoped[1]) or item["display"] != item["target"]):
                    raise ValueError("DELIVERY_SCOPED_ENUM_RECHECK")
                digest = value_hash(r["details_zh"])
                item = dict(item, target=digest, display=digest)
            if (value_hash(r["details_es"]) != item["source"] or value_hash(r["details_zh"]) != item["target"]
                    or len([x for x in r["details_es"].split("; ") if x in {"Sustancia: Válido", "Sustancia: Válido, Lavado", "Sustancia: Válido, Loción"}]) != 1):
                raise ValueError("DELIVERY_ENUM_RECHECK")
            r["reviewed_invalid_state"] = item
    # Existing approvals and display reviews remain mandatory. Never copy
    # text, change a price or create provenance from a research decision.
    from ..localization.research_qa import check_delivery
    check_delivery(keyed)
    return records
