from dataclasses import replace
import pytest
from action_tracker.localization import research_qa as rq
from action_tracker.localization.contracts import SourceFacts


@pytest.mark.parametrize("key", list(rq._SEGMENTS))
def test_segment_is_bound_to_original_context_and_only_one_change(monkeypatch, key):
    sku, field = key
    kind, attribute, old, new = rq._SEGMENTS[key]
    source = SourceFacts(sku=sku, name_es="Prueba", details_es="Sustancia: Válido")
    original, target = old + "Válido", new + "Válido"
    entry = dict(kind=kind, binding=rq.binding(source, field, original), reason="hold")
    monkeypatch.setattr(rq, "registry", lambda: {key: entry})
    hold, prior = rq.segment_review(source, field, target)
    assert prior == original and hold["attribute"] == attribute and hold["status"] == "PENDING"
    assert rq.decision(source, field, target)["kind"] == kind
    for changed in [target + "!", target.replace("Válido", "gel"), new + target, original, None]:
        assert rq.segment_review(source, field, changed) is None
    assert rq.segment_review(replace(source, spec_es="99 ml"), field, target) is None
    assert rq.segment_review(replace(source, sku="other"), field, target) is None
    assert rq.segment_review(source, "name", target) is None
    entry["kind"] = "P2"
    assert rq.segment_review(source, field, target) is None

