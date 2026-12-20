from dataclasses import replace
import pytest
from action_tracker.localization import research_qa as policy
from action_tracker.localization.contracts import SourceFacts
from action_tracker.localization.qa import guard_translation

SRC = SourceFacts(sku="sample", name_es="Cable", spec_es="3 m",
                  desc_es="Con un cable de 3 metros")
ZH = "配有3米线缆"


def check(monkeypatch, kind):
    issue = dict(field_name="description", rule_id="NUMERIC_DROPPED",
                 severity="BLOCKER", evidence={"missing": {"3": 1}})
    result = dict(findings=[issue], overall_ready=False, canonical_status="PASS")
    record = dict(binding=policy.binding(SRC, "description", ZH), reason="review",
                  kind=kind, signature=policy.signature([issue]))
    monkeypatch.setattr(policy, "registry", lambda: {("sample", "description"): record})
    return result


@pytest.mark.parametrize("kind", ["P2", "CONFLICT", "INSUFFICIENT", "SOURCE_ENUM"])
def test_review_scope(monkeypatch, kind):
    result = check(monkeypatch, kind)
    for field in policy.CONTEXT + ("sku",):
        changed = replace(SRC, **{field: getattr(SRC, field)+"!"})
        assert not policy.resolve(result.copy(), changed, "description", ZH, None)["overall_ready"]
    for value in ("", "配有2米线缆", "不带线缆"):
        assert not policy.resolve(result.copy(), SRC, "description", value, None)["overall_ready"]
    for key in ["spec", "name", "details"]:
        assert not policy.resolve(result.copy(), SRC, key, ZH, None)["overall_ready"]
    for more in (dict(canonical_status="FAIL"), dict(canonical_findings=[{}]),
                 dict(findings=result["findings"]*2)):
        assert not policy.resolve({**result, **more}, SRC, "description", ZH, None)["overall_ready"]
    checked = policy.resolve(result, SRC, "description", ZH, None)
    assert checked["overall_ready"] == (kind in ("P2", "CONFLICT"))
    assert checked.get("research_notes", checked["findings"])[0]["rule_id"] == "NUMERIC_DROPPED"


def test_conflict_reopens(monkeypatch):
    check(monkeypatch, "CONFLICT")
    row = dict(vars(SRC), desc_zh=ZH)
    policy.check_delivery({"sample": row})
    for key in ("spec_es", "desc_es", "desc_zh", "sku"):
        with pytest.raises(ValueError, match="RESEARCH_SOURCE_RECHECK"):
            policy.check_delivery({"sample": {**row, key: "changed"}})


def test_repeat_requires_equivalent_facts():
    src = replace(SRC, desc_es=SRC.desc_es+"\n"+SRC.desc_es)
    result = dict(findings=[dict(field_name="description", rule_id="NUMERIC_DROPPED",
                                severity="BLOCKER")], overall_ready=False, canonical_status="PASS")
    def audit(s):
        assert s.desc_es == SRC.desc_es
        return []
    assert policy.resolve(result.copy(), src, "description", ZH, audit)["overall_ready"]
    assert not policy.resolve(result.copy(), src, "description", ZH, lambda s: [1])["overall_ready"]
    changed = replace(src, desc_es=src.desc_es.replace("3", "5", 1))
    assert not policy.resolve(result.copy(), changed, "description", ZH, audit)["overall_ready"]
    assert not guard_translation(SRC, {"spec": "2米"}, ("spec",), production=True)["overall_ready"]


def test_display_only_requires_explicit_scope_and_exact_evidence(monkeypatch):
    result = check(monkeypatch, "INSUFFICIENT")
    entry = policy.registry()[("sample", "description")]
    entry["research_display_only"] = True
    matched = policy.resolve(result.copy(), SRC, "description", ZH, None)
    assert matched["overall_ready"] and matched["research_review"]["research_display_only"]
    assert matched["research_notes"][0]["disposition"] == "INSUFFICIENT"
    for src, value in [(replace(SRC, spec_es="4 m"), ZH), (SRC, "配有4米线缆")]:
        assert not policy.resolve(result.copy(), src, "description", value, None)["overall_ready"]
    result["findings"][0]["evidence"] = {"extra": {"4": 1}}
    assert not policy.resolve(result, SRC, "description", ZH, None)["overall_ready"]
