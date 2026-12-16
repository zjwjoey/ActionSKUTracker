from types import SimpleNamespace

import pytest

from action_tracker.operations import file_localization as gate


def case():
    row = dict(sku="1234567", spec_es="100 unidades", name_es="Toallitas", spec_zh="10片")
    edit = dict(sku=row["sku"], field="spec", target="100片", decision="CORRECTED", risk="HIGH",
                source_hash=gate.localization_field_source_hash(row, "spec"),
                before_sha256=gate.value_hash("10片"), target_sha256=gate.value_hash("100片"),
                review_note="100 unidades means 100 sheets")
    edit["semantic_review"] = dict(sku=row["sku"], field="spec", reviewer="agent:review",
        source_hash=edit["source_hash"], target_sha256=edit["target_sha256"],
        context_hash=gate.localization_source_hash(row), verdict="MEANING_MATCH",
        conflict=False, evidence_sufficient=True, basis=edit["review_note"])
    return row, edit


def apply(monkeypatch, row, edit, *, frozen=False, damaged=False, ready=True):
    monkeypatch.setattr(gate, "field_qa", lambda *args: dict(
        overall_ready=ready, canonical_status="PASS", findings=[], canonical_findings=[]))
    blocked = {row["sku"]: ["spec_zh"]} if frozen else {}
    engine = SimpleNamespace(knowledge={"source_damage_by_sku": {row["sku"]: ["spec_es"]} if damaged else {}})
    ledger = {"records": {}}
    gate._checked_edits(dict(approved_by="agent:review", approval_mode="OWNER_AUTHORIZED_PROXY", fields=[edit]),
                        {row["sku"]: row}, engine, blocked, ledger, "digest", "revision", human=False, listing={})
    return ledger["records"][row["sku"]]["fields"]["spec"]


def test_reviewed_numbers_do_not_need_owner(monkeypatch):
    row, edit = case()
    entry = apply(monkeypatch, row, edit)
    assert entry["review_status"] == "APPROVED"
    assert entry["semantic_review"] == edit["semantic_review"]


@pytest.mark.parametrize("change", [
    {"conflict": True}, {"conflict": None}, {"evidence_sufficient": False}, {"basis": " "},
    {"sku": "7654321"}, {"reviewer": "agent:someone"}, {"verdict": "UNKNOWN"},
    {"field": "details"}, {"source_hash": "stale"}, {"target_sha256": "stale"},
])
def test_review_must_match_even_at_low_risk(monkeypatch, change):
    row, edit = case()
    edit["risk"] = "LOW"
    edit["semantic_review"].update(change)
    with pytest.raises(ValueError, match="SEMANTIC_REVIEW_REQUIRED"):
        apply(monkeypatch, row, edit)


def test_changed_description_invalidates_cross_field_check(monkeypatch):
    row, edit = case()
    row["desc_es"] = "10 unidades"
    with pytest.raises(ValueError, match="SEMANTIC_REVIEW_REQUIRED"):
        apply(monkeypatch, row, edit)


@pytest.mark.parametrize("opts,reason", [
    ({"frozen": True}, "FIELD_BINDING_FAILED"), ({"damaged": True}, "SOURCE_DAMAGE"),
    ({"ready": False}, "QA_BLOCKED"),
])
def test_review_never_waives_guards(monkeypatch, opts, reason):
    with pytest.raises(ValueError, match=reason):
        apply(monkeypatch, *case(), **opts)
