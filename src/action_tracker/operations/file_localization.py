"""Apply an explicit field approval bundle to an isolated file generation."""
from __future__ import annotations

import hashlib
import json
import os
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
from ..localization.release_gate import CURRENT_FRESHNESS
from ..services.hashing import localization_field_source_hash, localization_source_hash
from ..services.listing_evidence import file_committed_listing_baseline
from ..services.runtime import RunLock
from .file_collection_quality import review_collection
from .file_pipeline import _APPROVALS_FILE, _CONTRACT, _FILES, _PATCH_FILE, _digest, _json, _matching_files, _root, _write_json, read_current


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
        rows = load_current(generation / _FILES["master"])
        load_dictionary_context(cfg)
        engine = LocalizationEngine(knowledge=KnowledgeLoader(Path(cfg["paths"]["dictionary_baseline"])).load())
        registry = conflict_tracking_from_config(cfg)
        blocked = pending_conflict_report(registry, rows.values())["blocked_fields_by_sku"] if registry else {}
        ledger = _json(generation / _APPROVALS_FILE) if _APPROVALS_FILE in current["files"] else {"records": {}}
        listing = file_committed_listing_baseline(cfg) if any(edit.get("source_recovery") for edit in approval["fields"]) else {}
        edits = _checked_edits(approval, rows, engine, blocked, ledger, approval_sha256, revision_id, human=human, listing=listing)
        target = root / "generations" / revision_id
        expected = {sku: {**row, **edits.get(sku, {})} for sku, row in rows.items()}
        file_names = (*_FILES.values(), _APPROVALS_FILE, _PATCH_FILE)
        manifest_identity = {"generation_id": revision_id, "parent_manifest_sha256": approval["base_manifest_sha256"]}
        if target.exists():
            recovered = _json(target / "commit.json")
            _matching_files(target, recovered["files"], file_names)
            expected_manifest = {**current, **manifest_identity, "files": recovered["files"]}
            state_ok = all(recovered["files"][name] == current["files"][name] for name in _FILES.values() if name != _FILES["master"])
            if (recovered != expected_manifest or not state_ok or recovered["files"][_PATCH_FILE] != approval_sha256
                    or _json(target / _APPROVALS_FILE) != ledger or load_current(target / _FILES["master"]) != expected):
                raise ValueError("FILE_LOCALIZATION_INTERRUPTED_REVISION_MISMATCH")
        else:
            stage = root / "staging" / uuid.uuid4().hex[:16]
            stage.mkdir(parents=True)
            for name in _FILES.values():
                (stage / name).parent.mkdir(parents=True, exist_ok=True)
                if name != _FILES["master"]:
                    shutil.copyfile(generation / name, stage / name)
            write_localization_revision(generation / _FILES["master"], stage / _FILES["master"], edits)
            if load_current(stage / _FILES["master"]) != expected:
                raise ValueError("FILE_LOCALIZATION_WORKBOOK_READBACK_MISMATCH")
            _write_json(stage / _APPROVALS_FILE, ledger)
            (stage / _PATCH_FILE).write_bytes(raw)
            _write_json(stage / "commit.json", {**current, **manifest_identity,
                                               "files": {name: _digest(stage / name) for name in file_names}})
            os.rename(stage, target)
        _write_json(root / "current.json", {"contract": _CONTRACT, "run_id": run_id, "generation_id": revision_id,
                                             "manifest_sha256": _digest(target / "commit.json")})
        return {"status": "APPLIED", "run_id": run_id, "revision_id": revision_id,
                "fields_written": sum(map(len, edits.values())), "fields_approved": len(approval["fields"]),
                "master": str(target / _FILES["master"])}
    finally:
        lock.release()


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


def _checked_edits(approval, rows, engine, blocked, ledger, digest, revision_id, *, human, listing):
    edits = {}
    seen = set()
    for edit in approval["fields"]:
        sku, field, target = edit["sku"], edit["field"], edit["target"]
        decision = edit.get("decision")
        if (field not in CANONICAL_AI_FIELDS or sku not in rows or not isinstance(target, str)
                or not target.strip() or target != target.strip() or target.startswith("=")
                or decision not in {"CORRECTED", "KEEP"} or not str(edit.get("review_note") or "").strip()
                or edit.get("risk") not in ({"LOW", "MEDIUM", "HIGH"} if human else {"LOW", "MEDIUM"})):
            raise ValueError(f"FILE_LOCALIZATION_FIELD_INVALID:{sku}:{field}")
        row, key = rows[sku], CANONICAL_TO_ZH[field]
        unchanged = target == row.get(key)
        if ((sku, key) in seen or key in blocked.get(sku, ()) or not str(row.get(CANONICAL_TO_SOURCE[field]) or "").strip()
                or value_hash(row.get(key)) != edit.get("before_sha256")
                or value_hash(target) != edit.get("target_sha256") or (decision == "KEEP") != unchanged
                or localization_field_source_hash(row, field) != edit.get("source_hash")):
            raise ValueError(f"FILE_LOCALIZATION_FIELD_BINDING_FAILED:{sku}:{field}")
        damage = engine.knowledge.get("source_damage_by_sku", {}).get(sku, ())
        source_key = CANONICAL_TO_SOURCE[field]
        recovered = _verified_spec_recovery(edit, row, listing.get(sku, {}))
        if edit.get("source_recovery") and not recovered:
            raise ValueError(f"FILE_LOCALIZATION_SOURCE_RECOVERY_MISMATCH:{sku}:{field}")
        if (source_key in damage or source_key.replace("_es", "_es_raw") in damage) and not recovered:
            raise ValueError(f"FILE_LOCALIZATION_SOURCE_DAMAGE:{sku}:{field}")
        qa = field_qa(engine, row, field, target)
        if not qa["overall_ready"]:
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
        if edit.get("source_recovery"):
            entry["fields"][field]["source_recovery"] = edit["source_recovery"]
    return edits
