"""Research QA decisions never grant translation approval or replace raw facts."""
import hashlib
import json
from functools import lru_cache
from pathlib import Path

VERSION = "ACTION_RESEARCH_QA_1"
CONTEXT = ("name_es", "cat1_es", "cat2_es", "spec_es", "desc_es", "details_es")
REVIEWABLE = frozenset({
    "SEMANTIC_FACT_DROPPED", "NUMERIC_DROPPED", "NUMERIC_ADDED",
    "PROTECTED_TOKEN_MISSING", "PROTECTED_TOKEN_CHANGED", "PROTECTED_TOKEN_ADDED",
    "MODEL_DROPPED", "SPANISH_RESIDUAL", "UNIT_DROPPED",
    "SOURCE_DETAILS_TYPED_VALUE_INVALID",
})


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def binding(source, field, text):
    return digest([source.sku, field, [getattr(source, k) for k in CONTEXT], text])


def signature(items):
    return digest(sorted(digest([i["rule_id"], i["field_name"], i["evidence"]]) for i in items))


@lru_cache(maxsize=1)
def registry():
    from .research_decisions import DECISIONS
    return DECISIONS


def decision(source, field, text):
    entry = registry().get((source.sku, field))
    if not entry:
        return None
    if binding(source, field, text) != entry["binding"]:
        return {"kind": "RECHECK", "reason": "Source context or translation changed"}
    return entry


def resolve(result, source, field, text, audit):
    items = result["findings"]
    if not source.sku or not isinstance(text, str) or not text.strip():
        return result
    entry = decision(source, field, text)
    if entry:
        result["research_review"] = {"kind": entry["kind"], "reason": entry["reason"]}
    if not items or any(x["rule_id"] not in REVIEWABLE or x["field_name"] != field for x in items):
        return result
    kind = reason = None
    if entry:
        if (entry["kind"] == "RECHECK" or signature(items) != entry["signature"]):
            result["research_review"]["kind"] = "RECHECK"
            return result
        kind, reason = entry["kind"], entry["reason"]
    elif field == "description" and all(x["rule_id"] in {
            "NUMERIC_DROPPED", "PROTECTED_TOKEN_MISSING"} for x in items):
        # A verbatim duplicate prose line can disappear only if every check
        # passes on the remaining lines. No collapsing similar quantities.
        from dataclasses import replace
        lines = source.desc_es.splitlines()
        unique = list(dict.fromkeys(lines))
        if (len(unique) < len(lines) and all(len(line.split()) >= 4
                for line in unique if lines.count(line) > 1)
                and not audit(replace(source, desc_es="\n".join(unique)))):
            kind, reason = "P2", "Identical repeated description lines, full facts retained"
    if not kind or kind not in {"P2", "CONFLICT", "SOURCE_ENUM", "INSUFFICIENT"}:
        return result
    result["research_review"] = {"kind": kind, "reason": reason}
    # A display acknowledgement never confirms the disputed attribute.
    if kind == "INSUFFICIENT" and entry.get("research_display_only") is True:
        result["research_review"]["research_display_only"] = True
    elif kind in {"INSUFFICIENT", "SOURCE_ENUM"}:
        return result
    result["research_notes"] = [dict(i, blocking=False, severity="INFO",
                                      original_severity=i["severity"], disposition=kind,
                                      review_reason=reason) for i in items]
    result.update(findings=[], status="PASS", fact_status="PASS",
                  overall_ready=result["canonical_status"] in {"PASS", "NOT_REQUIRED"}
                  and not result.get("canonical_findings"))
    return result


def check_delivery(keyed):
    from .contracts import SourceFacts, CANONICAL_TO_ZH

    for (sku, field), entry in registry().items():
        if entry["kind"] == "P2" or sku not in keyed:
            continue
        row = keyed[sku]
        current = decision(SourceFacts.from_record(row), field, row.get(CANONICAL_TO_ZH[field]))
        if not current or current["kind"] != entry["kind"]:
            raise ValueError(f"RESEARCH_SOURCE_RECHECK:{sku}:{field}")
