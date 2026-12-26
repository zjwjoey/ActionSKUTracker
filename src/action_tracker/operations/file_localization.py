"""Apply an explicit field approval bundle to an isolated file generation."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import uuid
from pathlib import Path

from ..excel.reader import load_current
from ..excel.writer import write_localization_revision
from ..exporting.dictionary_join import load_dictionary_context
from ..exporting.difference_whitelist import conflict_tracking_from_config, pending_conflict_report, value_hash
from ..localization.contracts import CANONICAL_AI_FIELDS, CANONICAL_TO_SOURCE, CANONICAL_TO_ZH, POLICY_VERSION, SourceFacts
from ..localization.engine import LocalizationEngine
from ..localization.knowledge import KnowledgeLoader
from ..localization.product_family import build_translation_context
from ..localization.qa import guard_translation
from ..localization.research_qa import registry as research_registry, segment_review, signature
from ..localization.release_gate import CURRENT_FRESHNESS
from ..services.hashing import localization_field_source_hash, localization_source_hash
from ..services.listing_evidence import file_committed_listing_baseline
from ..services.runtime import RunLock
from .file_delta import master_source, write_delta
from .file_collection_quality import review_collection
from .file_pipeline import _APPROVALS_FILE, _CONTRACT, _FILES, _PATCH_FILE, _digest, _json, verify_generation, _root, _write_json, read_current


def field_qa(engine: LocalizationEngine, row: dict, field: str, value: str) -> dict:
    source = SourceFacts.from_record(row)
    facts = engine.resolve(row).semantic_facts
    context = build_translation_context(row, field, semantic_facts=facts)
    return guard_translation(source, {field: value}, (field,), semantic_facts=facts,
                             terminology=tuple(engine.knowledge.get("terms", ())), context=context, production=True)


def apply_file_localization(cfg: dict, *, run_id: str, approval_path: Path, approval_sha256: str) -> dict:
    root = _root(cfg)
    if cfg["file_pipeline"].get("localization_apply_enabled") is not True:
        raise PermissionError("FILE_LOCALIZATION_APPLY_DISABLED")
    raw = approval_path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != approval_sha256:
        raise ValueError("FILE_LOCALIZATION_APPROVAL_HASH_MISMATCH")
    approval = json.loads(raw)
    if (approval.get("contract") != "ACTION_FILE_LOCALIZATION_PATCH_V1" or approval.get("run_id") != run_id
            or approval.get("policy_version") != POLICY_VERSION or not isinstance(approval.get("fields"), list)
            or not approval["fields"] or not str(approval.get("approval_evidence") or "").strip()
            or not str(approval.get("approved_by") or "").startswith(("human:", "agent:"))):
        raise ValueError("FILE_LOCALIZATION_APPROVAL_INVALID")
    human = approval.get("approval_mode") == "OWNER_DIRECT" and approval["approved_by"].startswith("human:")
    delegated = approval.get("approval_mode") == "OWNER_AUTHORIZED_PROXY" and approval["approved_by"].startswith("agent:")
    if not (human or delegated):
        raise ValueError("FILE_LOCALIZATION_APPROVAL_MODE_INVALID")
    revision_id = f"{run_id}_zh_{approval_sha256[:20]}"
    lock = RunLock(Path(cfg["paths"]["state"]))
    lock.acquire(run_id, command="file-localization-apply")
    try:
        generation, snapshot, current = read_current(cfg)
        if current["run_id"] != run_id:
            raise ValueError("FILE_LOCALIZATION_SOURCE_NOT_CURRENT")
        if generation.name == revision_id and _digest(generation / _PATCH_FILE) == approval_sha256:
            return {"status": "ALREADY_APPLIED", "revision_id": revision_id, "fields_written": 0}
        if _digest(generation / "commit.json") != approval.get("base_manifest_sha256"):
            raise ValueError("FILE_LOCALIZATION_BASE_CHANGED")
        report, qa = _json(snapshot / "run_report.json"), _json(snapshot / "qa_report.json")
        if (report.get("run_id") != run_id or report.get("dry_run") is not False
                or report.get("commit_status") != "FULL_COMMIT" or qa.get("passed") is not True
                or qa.get("state") != "PASS"):
            raise ValueError("FILE_LOCALIZATION_SOURCE_QA_BLOCKED")
        quality, _ = review_collection(cfg, report, prior_metrics=current.get("collection_history", ()))
        if quality.state not in {"COLLECTION_OK", "COLLECTION_WARN"}:
            raise ValueError("FILE_LOCALIZATION_COLLECTION_QUALITY_BLOCKED")
        source = master_source(generation, current)
        # File-only approvals must not load a database adapter, even transitively.
        lite = cfg["file_pipeline"].get("lite_database") is True
        if lite:
            from ..lite import store
            store.records(cfg, generation, current, for_review=True)
        rows = load_current(source)
        load_dictionary_context(cfg)
        engine = LocalizationEngine(knowledge=KnowledgeLoader(Path(cfg["paths"]["dictionary_baseline"])).load())
        registry = conflict_tracking_from_config(cfg)
        tracking = pending_conflict_report(registry, rows.values()) if registry else {}
        blocked = tracking.get("blocked_fields_by_sku", {})
        ledger = _json(generation / _APPROVALS_FILE) if _APPROVALS_FILE in current["files"] else {"records": {}}
        listing = file_committed_listing_baseline(cfg) if any(edit.get("source_recovery") for edit in approval["fields"]) else {}
        edits = _checked_edits(approval, rows, engine, blocked, ledger, approval_sha256, revision_id, human=human, listing=listing, tracking=tracking.get("entries", ()))
        target = root / "generations" / revision_id
        expected = {sku: {**row, **edits.get(sku, {})} for sku, row in rows.items()}
        file_names = (*_FILES.values(), _APPROVALS_FILE, _PATCH_FILE)
        manifest_identity = {"generation_id": revision_id, "parent_manifest_sha256": approval["base_manifest_sha256"]}
        if lite:
            from datetime import datetime, timezone
            stamp = datetime.now(timezone.utc).isoformat()
            saved = _json(target / _APPROVALS_FILE)["records"] if target.exists() else {}
            for change in approval["fields"]:
                sku, field = change["sku"], change["field"]
                entry = ledger["records"][sku]["fields"][field]
                entry["approved_at"] = saved[sku]["fields"][field]["approved_at"] if saved else stamp
        if target.exists():
            recovered = _json(target / "commit.json")
            verify_generation(target, recovered, file_names)
            expected_manifest = {**current, **manifest_identity, "files": recovered["files"]}
            state_ok = all(recovered["files"][name] == current["files"][name] for name in _FILES.values() if name != _FILES["master"])
            if (recovered != expected_manifest or not state_ok or recovered["files"][_PATCH_FILE] != approval_sha256
                    or _json(target / _APPROVALS_FILE) != ledger or load_current(master_source(target, recovered)) != expected):
                raise ValueError("FILE_LOCALIZATION_INTERRUPTED_REVISION_MISMATCH")
        else:
            stage = root / "staging" / uuid.uuid4().hex[:16]
            stage.mkdir(parents=True)
            base = generation.parent / run_id
            compact = cfg["file_pipeline"].get("compact_revisions") is True
            if compact:
                output = io.BytesIO()
                write_localization_revision(source, output, edits)
                master_hash = hashlib.sha256(output.getbuffer()).hexdigest()
                revised = write_delta(stage, base, output.getvalue(), master_hash)
            else:
                from .file_delta import base_dir
                (stage / "state").mkdir()
                for name in _FILES.values():
                    if name != _FILES["master"]:
                        shutil.copyfile(base_dir(generation, current) / name, stage / name)
                revised = stage / _FILES["master"]
                write_localization_revision(source, revised, edits)
                master_hash = _digest(revised)
            if load_current(revised) != expected:
                raise ValueError("FILE_LOCALIZATION_WORKBOOK_READBACK_MISMATCH")
            _write_json(stage / _APPROVALS_FILE, ledger)
            (stage / _PATCH_FILE).write_bytes(raw)
            files = {**current["files"], _FILES["master"]: master_hash,
                     _APPROVALS_FILE: _digest(stage / _APPROVALS_FILE), _PATCH_FILE: _digest(stage / _PATCH_FILE)}
            updated = {**current, **manifest_identity, "files": files}
            _write_json(stage / "commit.json", updated)
            if compact:
                for name in _FILES.values():
                    if name != _FILES["master"] and _digest(base / name) != files[name]:
                        raise ValueError("FILE_DELTA_STATE_CHANGED")
            else:
                verify_generation(stage, updated, file_names)
            os.rename(stage, target)
        pointer = {"contract": _CONTRACT, "run_id": run_id, "generation_id": revision_id,
                   "manifest_sha256": _digest(target / "commit.json")}
        if lite:
            store.revise(cfg,pointer,approval["base_manifest_sha256"],approval["fields"])
        else:
            _write_json(root / "current.json", pointer)
        return {"status": "APPLIED", "run_id": run_id, "revision_id": revision_id,
                "fields_written": sum(map(len, edits.values())), "fields_approved": len(approval["fields"]),
                "master": str(target / _FILES["master"]) if (target / _FILES["master"]).exists() else None,
                "commit_manifest": str(target / "commit.json")}
    finally:
        lock.release()


def _verified_category_recovery(edit: dict, row: dict, observed: dict) -> bool:
    """Recover only individually reviewed, hash-bound single-category cards."""
    proof = edit.get("source_recovery")
    if not isinstance(proof, dict) or edit.get("field") != "cat1":
        return False
    pins = {
        '3220067': ('Hobby', 'https://www.action.com/es-es/p/3220067/megaalbum-de-pegatinas/', 'bd00074187be00aa9d7ad69e0bf1d1ee3135a249f8ac8f0c7b7adface3739354'),
        '3219431': ('Cuidado personal', 'https://www.action.com/es-es/p/3219431/mascarilla-facial-doble-skin-bliss/', '8362c9bd2f0b0acec1c11df9af16c1e1d114c4e808f6419a0491c8ca02c7fa30'),
        '3207655': ('Oficina y papelería', 'https://www.action.com/es-es/p/3207655/album-fotografico-con-fundas-insertables/', 'dafd5139b55b720a2076f558c2254758b97d67cb064f90ac7b758de5a398c842'),
    }
    sku = edit.get("sku")
    if not isinstance(sku, str) or sku not in pins:
        return False
    category, url, digest = pins[sku]
    return (
        sku == row.get("sku") == observed.get("sku")
        and proof.get("kind") == "COMMITTED_OFFICIAL_LISTING_CATEGORY"
        and observed.get("_listing_evidence_confidence") == "COMMITTED_HASH_BOUND"
        and observed.get("_listing_evidence_hash") == proof.get("listing_evidence_hash") == digest
        and observed.get("_canonical_confirmation_pending") == []
        and observed.get("_listing_categories") == [category]
        and row.get("cat1_es") == observed.get("cat1_es") == proof.get("source_value") == category
        and row.get("product_url") == observed.get("product_url") == proof.get("official_url") == url
    )


def _verified_spec_recovery(edit: dict, row: dict, observed: dict) -> bool:
    """Resolve historical evidence damage only from the same committed official card."""
    proof = edit.get("source_recovery")
    if edit.get("field") != "spec" or not isinstance(proof, dict):
        return False
    return (
        proof.get("kind") == "COMMITTED_OFFICIAL_LISTING_SPEC"
        and observed.get("_listing_evidence_confidence") == "COMMITTED_HASH_BOUND"
        and bool(proof.get("listing_evidence_hash"))
        and proof["listing_evidence_hash"] == observed.get("_listing_evidence_hash")
        and observed.get("_canonical_confirmation_pending") == []
        and bool(row.get("product_url")) and row["product_url"] == observed.get("product_url") == proof.get("official_url")
        and bool(row.get("spec_es")) and row["spec_es"] == observed.get("spec_es") == proof.get("source_value")
    )


def owner_review_reason(field: str, before: str | None, target: str) -> str | None:
    """Legacy risk classification. A risk flag no longer requires an owner signature."""
    previous = before or ""
    if previous == target:
        return None
    if field in {"cat1", "cat2"}:
        return "CATEGORY"
    if re.findall(r"\d+(?:[.,]\d+)?", previous) != re.findall(r"\d+(?:[.,]\d+)?", target):
        return "NUMBERS"
    for code, pattern in (
        ("SIZE", r"(?<![A-Za-z])(?:[2-9]?X{0,3}[SL]|M|XXS|XXL)(?![A-Za-z])"),
        ("AUDIENCE", r"男童|女童|儿童|成人|婴儿|男士|女士|男孩|女孩|适用性别[：:]\s*[男女]"),
        ("TECH", r"(?<![A-Za-z])(?:USB(?:[- ]?[ABC])?|HDMI|RJ\d+|[A-Z]{1,5}[-.]?\d+[A-Z]*)(?![A-Za-z])"),
        ("UNITS", r"(?<=\d)\s*(?:千克|公斤|毫升|厘米|毫米|千瓦|伏特|升|克|瓦|伏|米|kg|mg|ml|cm|mm|g|[mLVW])"),
    ):
        def tokens(text):
            return [t.strip() for t in re.findall(pattern, text)]
        if tokens(previous) != tokens(target):
            return code
    return None


def semantic_review_matches(proof, row, sku, field, target, actor):
    """Verify an agent's per-field judgment, never infer it from a QA pass."""
    if not isinstance(proof, dict) or not isinstance(actor, str) or not actor.startswith("agent:") or not actor[6:].strip():
        return False
    scoped = segment_review(SourceFacts.from_record(row), field, target)
    if scoped:
        if (proof.get("verdict") != "SCOPED_TRANSLATION_MATCH" or proof.get("pending_attribute") != scoped[0]
                or proof.get("edit_evidence_sufficient") is not True):
            return False
    elif (proof.get("verdict") != "MEANING_MATCH" or proof.get("conflict") is not False
          or proof.get("evidence_sufficient") is not True or "pending_attribute" in proof):
        return False
    return (
        proof.get("reviewer") == actor
        and proof.get("sku") == sku == row.get("sku")
        and proof.get("field") == field
        and isinstance(proof.get("basis"), str) and bool(proof["basis"].strip())
        and bool(str(row.get(CANONICAL_TO_SOURCE[field]) or "").strip())
        and proof.get("source_hash") == localization_field_source_hash(row, field)
        and proof.get("context_hash") == localization_source_hash(row)
        and proof.get("target_sha256") == value_hash(target)
    )


def _scoped_edit(engine, row, field, target, qa, proof, actor):
    scoped = segment_review(SourceFacts.from_record(row), field, target)
    if (not scoped or scoped[1] != row.get(CANONICAL_TO_ZH[field])
            or not semantic_review_matches(proof, row, row["sku"], field, target, actor)
            or qa["canonical_findings"] or qa["canonical_status"] not in {"PASS", "NOT_REQUIRED"}):
        return False
    hold, original = scoped
    if hold["kind"] != "SOURCE_ENUM":
        return qa["overall_ready"] and qa.get("research_review", {}).get("kind") == hold["kind"]
    # The raw enum remains blocked. Require identical evidence AND run the normal
    # gate on every other attribute, excluding only the pinned invalid pair.
    issues = qa["findings"]
    if (len(issues) != 1 or issues[0]["rule_id"] != "SOURCE_DETAILS_TYPED_VALUE_INVALID"
            or signature(issues) != research_registry()[row["sku"], field]["signature"]):
        return False
    es, zh = "Sustancia: Válido; ", "来源异常：官网字段Sustancia=Válido；"
    if row["details_es"].count(es) != 1 or original.count(zh) != 1 or target.count(zh) != 1:
        return False
    projected = dict(row, details_es=row["details_es"].replace(es, "", 1))
    clean = field_qa(engine, projected, field, target.replace(zh, "", 1))
    return clean["overall_ready"] and not clean["findings"] and not clean["canonical_findings"]


def _checked_edits(approval, rows, engine, blocked, ledger, digest, revision_id, *, human, listing, tracking=()):
    edits = {}
    seen = set()
    for edit in approval["fields"]:
        sku, field, target = edit["sku"], edit["field"], edit["target"]
        decision = edit.get("decision")
        if (field not in CANONICAL_AI_FIELDS or sku not in rows or not isinstance(target, str)
                or not target.strip() or target != target.strip() or target.startswith("=")
                or decision not in {"CORRECTED", "KEEP"} or not str(edit.get("review_note") or "").strip()
                or edit.get("risk") not in {"LOW", "MEDIUM", "HIGH"}):
            raise ValueError(f"FILE_LOCALIZATION_FIELD_INVALID:{sku}:{field}")
        row, key = rows[sku], CANONICAL_TO_ZH[field]
        unchanged = target == row.get(key)
        locked = key in blocked.get(sku, ())
        if locked:
            active = [item for item in tracking if (item["sku"], item["field"]) == (sku, key)]
            # The only tracked exception must also pass _scoped_edit below.
            locked = not (len(active) == 1 and active[0]["requires_recheck"] is False
                          and active[0]["entry_id"] == "source-faithful:3208778:details_zh:c6a485ef8c7b"
                          and active[0]["observed_current_hash"] == value_hash(row.get(key))
                          and research_registry().get((sku, field), {}).get("kind") == "SOURCE_ENUM"
                          and segment_review(SourceFacts.from_record(row), field, target))
        if ((sku, key) in seen or locked or not str(row.get(CANONICAL_TO_SOURCE[field]) or "").strip()
                or value_hash(row.get(key)) != edit.get("before_sha256")
                or value_hash(target) != edit.get("target_sha256") or (decision == "KEEP") != unchanged
                or localization_field_source_hash(row, field) != edit.get("source_hash")):
            raise ValueError(f"FILE_LOCALIZATION_FIELD_BINDING_FAILED:{sku}:{field}")
        if not human and not semantic_review_matches(
                edit.get("semantic_review"), row, sku, field, target, approval["approved_by"]):
            raise ValueError(f"FILE_LOCALIZATION_SEMANTIC_REVIEW_REQUIRED:{sku}:{field}")
        damage = engine.knowledge.get("source_damage_by_sku", {}).get(sku, ())
        source_key = CANONICAL_TO_SOURCE[field]
        recovered = (_verified_spec_recovery(edit, row, listing.get(sku, {}))
                     or _verified_category_recovery(edit, row, listing.get(sku, {})))
        if edit.get("source_recovery") and not recovered:
            raise ValueError(f"FILE_LOCALIZATION_SOURCE_RECOVERY_MISMATCH:{sku}:{field}")
        if (source_key in damage or source_key.replace("_es", "_es_raw") in damage) and not recovered:
            raise ValueError(f"FILE_LOCALIZATION_SOURCE_DAMAGE:{sku}:{field}")
        qa = field_qa(engine, row, field, target)
        # A research display acknowledgement is never write permission.
        registered = research_registry().get((sku, field), {})
        protected = registered.get("kind") in {"CONFLICT", "INSUFFICIENT", "SOURCE_ENUM"}
        if protected:
            if human or not _scoped_edit(engine, row, field, target, qa, edit.get("semantic_review"), approval["approved_by"]):
                raise ValueError(f"FILE_LOCALIZATION_SOURCE_REVIEW_REQUIRED:{sku}:{field}")
        elif not qa["overall_ready"]:
            codes = [item.get("code") or item["rule_id"] for item in (*qa["findings"], *qa["canonical_findings"])]
            raise ValueError(f"FILE_LOCALIZATION_QA_BLOCKED:{sku}:{field}:{','.join(codes)}")
        seen.add((sku, key))
        if not unchanged:
            edits.setdefault(sku, {})[key] = target
        entry = ledger["records"].setdefault(sku, {"fields": {}})
        entry["zh_source_hash"] = localization_source_hash(row)
        entry["fields"][field] = {"source_hash": edit["source_hash"], "target": target, "review_status": "APPROVED",
                                     "freshness_status": CURRENT_FRESHNESS, "qa_status": "PASS", "canonical_qa_status": qa["canonical_status"],
                                     "approval_sha256": digest, "approved_by": approval["approved_by"],
                                     "applied_commit_id": revision_id, "source": "CODEX_SOURCE_REVIEW",
                                     "approval_mode": approval["approval_mode"], "policy_version": POLICY_VERSION}
        if protected:
            entry["fields"][field]["pending_attribute"] = edit["semantic_review"]["pending_attribute"]
        if qa.get("research_notes"):
            entry["fields"][field]["research_notes"] = qa["research_notes"]
        if not human:
            entry["fields"][field]["semantic_review"] = edit["semantic_review"]
        if edit.get("source_recovery"):
            entry["fields"][field]["source_recovery"] = edit["source_recovery"]
    return edits
