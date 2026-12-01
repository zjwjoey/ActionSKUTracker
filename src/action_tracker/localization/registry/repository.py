from __future__ import annotations

from contextlib import nullcontext
from itertools import islice
import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from ...database.connection import active_recovery_epoch, active_recovery_task_id, connect, write_transaction
from ...database.schema import migrate_v2
from ..hashes import SOURCE_HASH_CONTRACT_VERSION, canonical_json, value_hash
from ..memory.repository import normalize_memory_source
from ..contracts import SourceFacts, source_hash


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class LocalizationRegistry:
    """Append-only registry for source versions, revisions, TM and terms.

    This registry is intentionally independent from production Apply.  Adding
    a source or model revision is safe; a caller must still use the existing
    field-level approval gate before changing the PRIMARY projection.
    """

    def __init__(self, path: Path, *, role: str = "SHADOW"):
        self.path = Path(path)
        self._read_conn: sqlite3.Connection | None = None
        migrate_v2(self.path, role=role)

    def _read_connection(self) -> sqlite3.Connection:
        if self._read_conn is None:
            self._read_conn = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
            self._read_conn.row_factory = sqlite3.Row
            self._read_conn.execute("PRAGMA query_only = ON")
        return self._read_conn

    def close(self) -> None:
        if self._read_conn is not None:
            self._read_conn.close()
            self._read_conn = None

    def _operation_identifier(self, operation: str, *identity) -> str:
        task_id = active_recovery_task_id(self.path)
        if task_id is None:
            return str(uuid.uuid4())
        return str(uuid.uuid5(uuid.NAMESPACE_URL, canonical_json(
            {"task_id": task_id, "operation": operation, "identity": identity}
        )))

    def register_source(self, official_sku: str, fields: Mapping[str, Any], source_hash: str, *, observed_at: str, source_run_id: str | None = None, hash_contract_version: str = SOURCE_HASH_CONTRACT_VERSION, raw_fields: Mapping[str, Any] | None = None, normalized_fields: Mapping[str, Any] | None = None, source_quality_status: str = "UNKNOWN") -> str:
        batch_id = value_hash(canonical_json([official_sku, source_hash, hash_contract_version]))
        with write_transaction(self.path, operation="registry-source", run_id=source_run_id or official_sku,
                               batch_id=batch_id, validate_replay=True) as db:
            return self._register_source(db, official_sku, fields, source_hash, observed_at=observed_at,
                                         source_run_id=source_run_id, hash_contract_version=hash_contract_version,
                                         raw_fields=raw_fields, normalized_fields=normalized_fields,
                                         source_quality_status=source_quality_status)

    def _register_source(self, db, official_sku: str, fields: Mapping[str, Any], source_hash: str, *, observed_at: str, source_run_id: str | None = None, hash_contract_version: str = SOURCE_HASH_CONTRACT_VERSION, raw_fields: Mapping[str, Any] | None = None, normalized_fields: Mapping[str, Any] | None = None, source_quality_status: str = "UNKNOWN") -> str:
        source_id = str(uuid.uuid4())
        payload = canonical_json(dict(fields))
        raw_payload = canonical_json(dict(raw_fields)) if raw_fields is not None else None
        normalized_payload = canonical_json(dict(normalized_fields or fields))
        raw_hash = value_hash(raw_payload) if raw_payload is not None else None
        normalized_hash = value_hash(normalized_payload)
        row = db.execute("SELECT source_version_id FROM translation_source_versions WHERE official_sku=? AND source_hash=? AND hash_contract_version=?", (official_sku, source_hash, hash_contract_version)).fetchone()
        if row:
            return str(row[0])
        # Freshness is field-level.  A changed spec must not invalidate an
        # already approved name/category translation.  Capture the latest
        # prior unit/revision per field before inserting the immutable new
        # source version, then stale only fields whose source_text_hash
        # actually changed.
        prior_rows = db.execute("""SELECT u.field_name,u.source_text_hash,u.current_revision_id,
                r.target_text,r.target_hash,r.provider,r.model,r.request_hash,r.response_hash,
                r.provider_call_id,r.provenance_json,r.request_id,r.policy_version,
                r.terminology_version,r.tm_version,r.repair_reason,r.qa_status,
                r.canonical_qa_status,r.review_status,r.approved_by,r.approved_at
            FROM translation_units u
            JOIN translation_source_versions s ON s.source_version_id=u.source_version_id
            LEFT JOIN translation_revisions r ON r.revision_id=u.current_revision_id
            WHERE s.official_sku=?
              AND s.source_version_id=(SELECT source_version_id FROM translation_source_versions
                WHERE official_sku=? ORDER BY created_at DESC LIMIT 1)""", (official_sku, official_sku)).fetchall()
        prior_by_field = {str(row[0]): row for row in prior_rows}
        db.execute("INSERT INTO translation_source_versions(source_version_id,official_sku,source_hash,hash_contract_version,source_fields_json,raw_fact_hash,normalized_fact_hash,raw_fact_json,normalized_fact_json,source_quality_status,observed_at,source_run_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", (source_id, official_sku, source_hash, hash_contract_version, payload, raw_hash, normalized_hash, raw_payload, normalized_payload, source_quality_status, observed_at, source_run_id, _now()))
        for field_name, value in fields.items():
            if value is None:
                continue
            unit_id = str(uuid.uuid4())
            text = str(value)
            field_key = str(field_name)
            text_hash = value_hash(text)
            prior = prior_by_field.get(field_key)
            reusable = bool(prior and str(prior[1]) == text_hash and prior[3] is not None
                            and str(prior[16] or "").upper() == "PASS"
                            and str(prior[17] or "NOT_RUN").upper() in {"PASS", "NOT_REQUIRED"}
                            and str(prior[18] or "").upper() in {"APPROVED", "HUMAN_REVIEWED", "LOCKED"})
            db.execute("INSERT INTO translation_units(unit_id,source_version_id,field_name,source_text,source_text_hash,target_language,status,current_revision_id,freshness_status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)", (unit_id, source_id, field_key, text, text_hash, "zh", "APPROVED" if reusable else "PENDING", None, "FRESH", _now(), _now()))
            if reusable:
                revision_id = str(uuid.uuid4())
                db.execute("""INSERT INTO translation_revisions(
                    revision_id,unit_id,revision,target_text,target_hash,provider,model,
                    request_hash,response_hash,provider_call_id,provenance_json,request_id,
                    policy_version,terminology_version,tm_version,source_hash,parent_revision_id,
                    repair_reason,qa_status,canonical_qa_status,review_status,approved_by,
                    approved_at,created_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
                    revision_id, unit_id, 1, prior[3], prior[4], prior[5], prior[6], prior[7],
                    prior[8], prior[9], prior[10], prior[11], prior[12], prior[13], prior[14],
                    source_hash, str(prior[2]) if prior[2] else None,
                    "FIELD_SOURCE_UNCHANGED_REUSE", prior[16], prior[17], prior[18],
                    prior[19], prior[20], _now()))
                db.execute("UPDATE translation_units SET current_revision_id=? WHERE unit_id=?", (revision_id, unit_id))
                db.execute("INSERT INTO translation_revision_events(event_id,revision_id,event_type,actor,evidence_json,occurred_at) VALUES(?,?,?,?,?,?)", (str(uuid.uuid4()), revision_id, "REUSED", "system:field-freshness", json.dumps({"source_hash": source_hash, "field_name": field_key, "parent_revision_id": prior[2], "qa_status": prior[16], "canonical_qa_status": prior[17]}, ensure_ascii=False, sort_keys=True), _now()))

        # Mark only changed fields stale across prior source versions.
        for field_key, prior in prior_by_field.items():
            new_value = fields.get(field_key)
            new_hash = value_hash(str(new_value)) if new_value is not None else None
            if new_hash == str(prior[1]):
                continue
            db.execute("""UPDATE translation_units SET freshness_status='STALE',status='STALE',updated_at=?
                WHERE field_name=? AND source_version_id IN
                (SELECT source_version_id FROM translation_source_versions WHERE official_sku=? AND source_version_id<>?)""", (_now(), field_key, official_sku, source_id))
            db.execute("""UPDATE translation_revisions SET review_status='STALE'
                WHERE unit_id IN (SELECT unit_id FROM translation_units WHERE field_name=?
                    AND source_version_id IN (SELECT source_version_id FROM translation_source_versions WHERE official_sku=? AND source_version_id<>?))
                  AND review_status IN ('APPROVED','HUMAN_REVIEWED','LOCKED')""", (field_key, official_sku, source_id))
        return source_id

    def record_provider_call(self, *, provider: str, model: str, request_hash: str, response_hash: str | None, source_hash: str, status: str, usage: Mapping[str, Any] | None = None, error_code: str | None = None, request_id: str | None = None, latency_ms: int | None = None, retry_count: int = 0, cost_estimate: float | None = None, artifact_ref: str | None = None) -> str:
        call_id = self._operation_identifier(
            "record_provider_call", provider, model, request_hash, response_hash, source_hash, status, usage, error_code, request_id, latency_ms, retry_count, cost_estimate, artifact_ref,
        )
        with write_transaction(self.path, operation="record_provider_call", run_id="translation_provider_calls",
                               batch_id=call_id, validate_replay=True) as db:
            if db.execute("SELECT 1 FROM translation_provider_calls WHERE call_id=?", (call_id,)).fetchone():
                return call_id
            db.execute("INSERT INTO translation_provider_calls(call_id,provider,model,request_hash,response_hash,source_hash,status,usage_json,request_id,latency_ms,retry_count,cost_estimate,artifact_ref,error_code,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (call_id, provider, model, request_hash, response_hash, source_hash, status, json.dumps(dict(usage or {}), ensure_ascii=False, sort_keys=True), request_id, latency_ms, retry_count, cost_estimate, artifact_ref, error_code, _now()))
        return call_id

    def record_revision(self, *, unit_id: str, target_text: str, provider: str, model: str, request_hash: str, response_hash: str, qa_status: str = "PENDING", canonical_qa_status: str = "NOT_REQUIRED", review_status: str = "PENDING", request_id: str | None = None, policy_version: str | None = None, terminology_version: str | None = None, tm_version: str | None = None, source_hash: str | None = None, parent_revision_id: str | None = None, repair_reason: str | None = None, provider_call_id: str | None = None, provenance: Mapping[str, Any] | None = None) -> str:
        revision_id = self._operation_identifier(
            "record_revision", unit_id, target_text, provider, model, request_hash, response_hash, qa_status, canonical_qa_status, review_status, request_id, policy_version, terminology_version, tm_version, source_hash, parent_revision_id, repair_reason, provider_call_id, provenance,
        )
        with write_transaction(self.path, operation="record_revision", run_id="translation_revisions",
                               batch_id=revision_id, validate_replay=True) as db:
            if db.execute("SELECT 1 FROM translation_revisions WHERE revision_id=?", (revision_id,)).fetchone():
                return revision_id
            row = db.execute("SELECT COALESCE(MAX(revision),0) FROM translation_revisions WHERE unit_id=?", (unit_id,)).fetchone()
            revision = int(row[0]) + 1
            provenance_payload = dict(provenance or {})
            provenance_payload.setdefault("canonical_qa_status", canonical_qa_status)
            db.execute("INSERT INTO translation_revisions(revision_id,unit_id,revision,target_text,target_hash,provider,model,request_hash,response_hash,provider_call_id,provenance_json,request_id,policy_version,terminology_version,tm_version,source_hash,parent_revision_id,repair_reason,qa_status,canonical_qa_status,review_status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (revision_id, unit_id, revision, target_text, value_hash(target_text), provider, model, request_hash, response_hash, provider_call_id, json.dumps(provenance_payload, ensure_ascii=False, sort_keys=True, default=str), request_id, policy_version, terminology_version, tm_version, source_hash, parent_revision_id, repair_reason, qa_status, canonical_qa_status, review_status, _now()))
            unit_status = "APPROVED" if str(review_status).upper() in {"APPROVED", "HUMAN_REVIEWED", "LOCKED"} else ("REVIEW_REQUIRED" if str(qa_status).upper() == "PASS" else "BLOCKED")
            db.execute("UPDATE translation_units SET current_revision_id=?,status=?,updated_at=? WHERE unit_id=?", (revision_id, unit_status, _now(), unit_id))
        return revision_id

    def record_revision_for_sku(self, official_sku: str, field_name: str, target_text: str, *, source_hash: str,
                                provider: str, repair_reason: str, parent_revision_id: str | None = None,
                                qa_status: str = "PENDING", model: str | None = None,
                                request_hash: str | None = None, response_hash: str | None = None,
                                request_id: str | None = None, provider_call_id: str | None = None,
                                provenance: Mapping[str, Any] | None = None,
                                terminology_version: str | None = None,
                                canonical_qa_status: str = "NOT_REQUIRED",
                                canonical_findings: Iterable[Mapping[str, Any]] = ()) -> str:
        """Create a field-only repair revision without overwriting its parent."""
        canonical = {"name": "name_es", "cat1": "cat1_es", "cat2": "cat2_es", "spec": "spec_es", "description": "desc_es", "details": "details_es"}.get(field_name, field_name)
        with connect(self.path) as db:
            row = db.execute("""SELECT u.unit_id FROM translation_units u
                JOIN translation_source_versions s ON s.source_version_id=u.source_version_id
                WHERE s.official_sku=? AND s.source_hash=? AND u.field_name IN (?,?) LIMIT 1""", (official_sku, source_hash, field_name, canonical)).fetchone()
        if not row:
            raise ValueError("TRANSLATION_UNIT_NOT_FOUND_FOR_REPAIR")
        # Deterministic/TM/manual resolutions have no external request.  Only
        # those sources may use a local value digest as provenance; provider
        # resolutions must pass their real request/response hashes.
        digest = value_hash(target_text)
        revision_provenance = dict(provenance or {})
        revision_provenance.setdefault("canonical_qa_status", canonical_qa_status)
        revision_provenance.setdefault("canonical_qa_findings", [dict(item) for item in canonical_findings])
        return self.record_revision(
            unit_id=str(row[0]), target_text=target_text, provider=provider,
            model=model or provider, request_hash=request_hash or digest,
            response_hash=response_hash or digest, request_id=request_id,
            provider_call_id=provider_call_id, provenance=revision_provenance,
            terminology_version=terminology_version, source_hash=source_hash,
            parent_revision_id=parent_revision_id, repair_reason=repair_reason,
            qa_status=qa_status, canonical_qa_status=canonical_qa_status,
        )

    def record_finding(self, revision_id: str, *, rule_id: str, severity: str, evidence: Mapping[str, Any], status: str = "OPEN", field_name: str | None = None, qa_layer: str = "FACT", blocking: bool = True) -> str:
        finding_id = self._operation_identifier(
            "record_finding", revision_id, rule_id, severity, evidence, status, field_name, qa_layer, blocking,
        )
        with write_transaction(self.path, operation="record_finding", run_id="translation_qa_findings",
                               batch_id=finding_id, validate_replay=True) as db:
            if db.execute("SELECT 1 FROM translation_qa_findings WHERE finding_id=?", (finding_id,)).fetchone():
                return finding_id
            db.execute("INSERT INTO translation_qa_findings(finding_id,revision_id,rule_id,severity,field_name,qa_layer,blocking,status,evidence_json,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)", (finding_id, revision_id, rule_id, severity, field_name, qa_layer, int(bool(blocking)), status, json.dumps(dict(evidence), ensure_ascii=False, sort_keys=True, default=str), _now()))
        return finding_id

    @staticmethod
    def _insert_revision_event(db, event_id, revision_id, event_type, actor, evidence=None):
        db.execute(
            "INSERT INTO translation_revision_events(event_id,revision_id,event_type,actor,evidence_json,occurred_at) "
            "VALUES(?,?,?,?,?,?)",
            (event_id, revision_id, event_type, actor,
             json.dumps(dict(evidence or {}), ensure_ascii=False, sort_keys=True, default=str), _now()),
        )

    def _revision_event(self, revision_id: str, event_type: str, actor: str, evidence: Mapping[str, Any] | None = None) -> None:
        event_id = self._operation_identifier("revision-event", revision_id, event_type, actor, evidence)
        with write_transaction(self.path, operation="revision-event", run_id=revision_id,
                               batch_id=event_id, validate_replay=True) as db:
            if not db.execute("SELECT 1 FROM translation_revision_events WHERE event_id=?", (event_id,)).fetchone():
                self._insert_revision_event(db, event_id, revision_id, event_type, actor, evidence)

    def record_policy_decision(self, revision_id: str, *, decision: str, policy_id: str,
                               policy_version: str, evidence: Mapping[str, Any] | None = None) -> None:
        """Persist auto-validation provenance in the existing revision log."""
        self._revision_event(
            revision_id,
            "AUTO_VALIDATED" if decision == "AUTO_VALIDATED" else "POLICY_REVIEW_REQUIRED",
            "workflow-v2:auto-policy",
            {"decision": decision, "policy_id": policy_id, "policy_version": policy_version, **dict(evidence or {})},
        )

    def approve_revision(self, revision_id: str, *, actor: str, auto: bool = False) -> bool:
        if auto:
            with connect(self.path) as db:
                row = db.execute("SELECT value FROM schema_metadata WHERE key='auto_approval_enabled'").fetchone()
            if not row or str(row[0]).lower() not in {"1", "true", "yes"}:
                raise ValueError("AUTO_APPROVAL_DISABLED")
        event_type = "AUTO_APPROVED" if auto else "APPROVED"
        event_id = self._operation_identifier("approve-revision", revision_id, actor, auto)
        with write_transaction(self.path, operation="approve-revision", run_id=revision_id,
                               batch_id=event_id, validate_replay=True) as db:
            row = db.execute("SELECT qa_status,canonical_qa_status,review_status FROM translation_revisions WHERE revision_id=?", (revision_id,)).fetchone()
            if not row or str(row[0]).upper() != "PASS" or str(row[1] or "NOT_RUN").upper() not in {"PASS", "NOT_REQUIRED"}:
                return False
            blockers = db.execute("SELECT COUNT(*) FROM translation_qa_findings WHERE revision_id=? AND status='OPEN' AND severity IN ('BLOCKER','ERROR','HIGH')", (revision_id,)).fetchone()[0]
            if blockers:
                return False
            if db.execute("SELECT 1 FROM translation_revision_events WHERE event_id=?", (event_id,)).fetchone():
                return row[2] == "APPROVED"
            approved_at = _now()
            cur = db.execute("UPDATE translation_revisions SET review_status='APPROVED',approved_by=?,approved_at=? WHERE revision_id=? AND review_status NOT IN ('REJECTED','SUPERSEDED','STALE')", (actor, approved_at, revision_id))
            if cur.rowcount != 1:
                return False
            db.execute("UPDATE translation_units SET status='APPROVED',updated_at=? WHERE current_revision_id=?", (approved_at, revision_id))
            self._insert_revision_event(db, event_id, revision_id, event_type, actor)
        return True

    def restore_unit_freshness_delegated(self, revision_id: str, *, actor: str, grant: Mapping[str, Any]) -> dict[str, Any]:
        """Rebind a reviewed current-source unit without bypassing source QA."""
        from ..delegated_approval import CURRENT_VERSION, validate_delegated_revision
        if grant.get("contract") != CURRENT_VERSION:
            raise PermissionError("DELEGATION_CURRENT_SCOPE_REQUIRED")
        event_id = self._operation_identifier("restore_unit_freshness_delegated", revision_id, actor, grant)
        with write_transaction(self.path, operation="restore_unit_freshness_delegated", run_id=revision_id,
                               batch_id=event_id, validate_replay=True) as db:
            evidence = validate_delegated_revision(db, grant, actor=actor, revision_id=revision_id,
                require_approved=False, allow_stale_unit=True)
            fresh = db.execute("SELECT freshness_status FROM translation_units WHERE current_revision_id=?", (revision_id,)).fetchone()
            if fresh[0] == "FRESH":
                return {"status": "ALREADY_FRESH"}
            db.execute("UPDATE translation_units SET freshness_status='FRESH',updated_at=? WHERE current_revision_id=?",
                       (_now(), revision_id))
            self._insert_revision_event(db, event_id, revision_id, "OWNER_DELEGATED_FRESHNESS_REBOUND", actor, evidence)
        return {"status": "FRESH"}

    def approve_revision_delegated(self, revision_id: str, *, actor: str, grant: Mapping[str, Any]) -> dict[str, Any]:
        """Approve one reviewed revision under its explicit Owner scope."""
        from ..delegated_approval import validate_delegated_revision
        batch_id = self._operation_identifier("delegated-approval", revision_id, actor, grant)
        with write_transaction(self.path, operation="delegated-approval", run_id=revision_id,
                               batch_id=batch_id, validate_replay=True) as db:
            evidence = validate_delegated_revision(db, grant, actor=actor, revision_id=revision_id, require_approved=False)
            previous = db.execute("SELECT review_status,approved_by FROM translation_revisions WHERE revision_id=?", (revision_id,)).fetchone()
            if previous[0] == "APPROVED":
                if previous[1] != actor:
                    raise PermissionError("DELEGATION_EXISTING_APPROVAL_OWNER")
                validate_delegated_revision(db, grant, actor=actor, revision_id=revision_id)
                return {"status": "ALREADY_APPROVED", **evidence}
            now = _now()
            db.execute("UPDATE translation_revisions SET review_status='APPROVED',approved_by=?,approved_at=? WHERE revision_id=?", (actor, now, revision_id))
            db.execute("UPDATE translation_units SET status='APPROVED',updated_at=? WHERE current_revision_id=?", (now, revision_id))
            db.execute("INSERT INTO translation_revision_events(event_id,revision_id,event_type,actor,evidence_json,occurred_at) VALUES(?,?,?,?,?,?)", (str(uuid.uuid4()), revision_id, "OWNER_DELEGATED_APPROVED", actor, json.dumps(evidence, ensure_ascii=False, sort_keys=True), now))
            return {"status": "APPROVED", **evidence}

    def restore_unit_freshness(self, revision_id: str, *, source_hash: str, actor: str) -> bool:
        """Restore an omitted FRESH state only for a current, approved revision."""
        if not str(actor or "").startswith("human:"):
            raise ValueError("FRESHNESS_RESTORE_ACTOR_REQUIRED")
        event_id = self._operation_identifier("restore_unit_freshness", revision_id, source_hash, actor)
        with write_transaction(self.path, operation="restore_unit_freshness", run_id=revision_id,
                               batch_id=event_id, validate_replay=True) as db:
            row = db.execute("""SELECT u.unit_id,u.freshness_status,r.qa_status,r.canonical_qa_status,r.review_status
                FROM translation_revisions r JOIN translation_units u ON u.unit_id=r.unit_id
                JOIN translation_source_versions s ON s.source_version_id=u.source_version_id
                WHERE r.revision_id=? AND u.current_revision_id=r.revision_id AND r.source_hash=? AND s.source_hash=?""", (revision_id, source_hash, source_hash)).fetchone()
            if not row or str(row[2]) != "PASS" or str(row[3] or "NOT_RUN") not in {"PASS", "NOT_REQUIRED"} or str(row[4]) not in {"APPROVED", "HUMAN_REVIEWED", "LOCKED"}:
                return False
            blockers = db.execute("SELECT COUNT(*) FROM translation_qa_findings WHERE revision_id=? AND status='OPEN' AND severity IN ('BLOCKER','ERROR','HIGH')", (revision_id,)).fetchone()[0]
            if blockers:
                return False
            if db.execute("SELECT 1 FROM translation_revision_events WHERE event_id=?", (event_id,)).fetchone():
                return str(row[1]) == "FRESH"
            db.execute("UPDATE translation_units SET freshness_status='FRESH',status='APPROVED',updated_at=? WHERE unit_id=?", (_now(), row[0]))
            self._insert_revision_event(db, event_id, revision_id, "FRESHNESS_RESTORED", actor, {"source_hash": source_hash})
        return True

    def reject_revision(self, revision_id: str, *, actor: str, reason: str = "") -> bool:
        event_id = self._operation_identifier("reject-revision", revision_id, actor, reason)
        with write_transaction(self.path, operation="reject-revision", run_id=revision_id,
                               batch_id=event_id, validate_replay=True) as db:
            if db.execute("SELECT 1 FROM translation_revision_events WHERE event_id=?", (event_id,)).fetchone():
                row = db.execute("SELECT review_status FROM translation_revisions WHERE revision_id=?", (revision_id,)).fetchone()
                return bool(row and row[0] == "REJECTED")
            cur = db.execute("UPDATE translation_revisions SET review_status='REJECTED' WHERE revision_id=? AND review_status NOT IN ('APPROVED','SUPERSEDED')", (revision_id,))
            if cur.rowcount:
                self._insert_revision_event(db, event_id, revision_id, "REJECTED", actor, {"reason": reason})
        return cur.rowcount == 1

    def get_current_approved_revision(self, official_sku: str, field_name: str, source_hash: str) -> dict[str, Any] | None:
        canonical = {"name": "name_es", "cat1": "cat1_es", "cat2": "cat2_es", "spec": "spec_es", "description": "desc_es", "details": "details_es"}.get(field_name, field_name)
        db = self._read_connection()
        row = db.execute("""SELECT r.* FROM translation_revisions r JOIN translation_units u ON u.unit_id=r.unit_id
                JOIN translation_source_versions s ON s.source_version_id=u.source_version_id
                WHERE s.official_sku=? AND u.field_name IN (?,?) AND r.source_hash=?
                  AND u.freshness_status='FRESH'
                  AND r.review_status IN ('APPROVED','HUMAN_REVIEWED','LOCKED') AND r.qa_status='PASS'
                  AND COALESCE(r.canonical_qa_status,'NOT_RUN') IN ('PASS','NOT_REQUIRED')
                  AND NOT EXISTS (SELECT 1 FROM translation_qa_findings f WHERE f.revision_id=r.revision_id AND f.status='OPEN' AND f.severity IN ('BLOCKER','ERROR','HIGH'))
                ORDER BY r.revision DESC LIMIT 1""", (official_sku, field_name, canonical, source_hash)).fetchone()
        return dict(row) if row else None

    def record_response(self, *, official_sku: str, source_fields: Mapping[str, Any], source_hash_value: str, observed_at: str, source_run_id: str | None, response: Any, qa: Mapping[str, Any]) -> dict[str, Any]:
        """Persist one provider call and field revisions into the shadow registry."""
        source_id = self.register_source(official_sku, source_fields, source_hash_value, observed_at=observed_at, source_run_id=source_run_id)
        provider_call_id = self.record_provider_call(provider=response.provider, model=response.model, request_hash=response.request_hash, response_hash=response.response_hash, source_hash=source_hash_value, status="COMPLETED", usage=response.usage, request_id=response.request_id, retry_count=int((response.usage or {}).get("retry_count", 0) or 0))
        revisions = []
        with connect(self.path) as db:
            units = {str(row["field_name"]): str(row["unit_id"]) for row in db.execute("SELECT unit_id,field_name FROM translation_units WHERE source_version_id=?", (source_id,)).fetchall()}
        findings = list(qa.get("findings") or ()) if isinstance(qa, Mapping) else []
        canonical_payload = qa.get("canonical") if isinstance(qa, Mapping) and isinstance(qa.get("canonical"), Mapping) else {}
        findings.extend(list(canonical_payload.get("findings") or ()))
        for field_name, value in response.fields.items():
            unit_id = units.get(field_name) or units.get({"name": "name_es", "cat1": "cat1_es", "cat2": "cat2_es", "spec": "spec_es", "description": "desc_es", "details": "details_es"}.get(field_name, field_name))
            if not unit_id:
                continue
            canonical = canonical_payload
            canonical_status = str(qa.get("canonical_qa_status") or canonical.get("status") or "NOT_REQUIRED")
            revision_id = self.record_revision(unit_id=unit_id, target_text=str(value), provider=response.provider, model=response.model, request_hash=response.request_hash, response_hash=response.response_hash, request_id=response.request_id, provider_call_id=provider_call_id, provenance={"provider": response.provider, "model": response.model, "request_id": response.request_id, "request_hash": response.request_hash, "response_hash": response.response_hash, "usage": dict(response.usage or {}), "family_id": qa.get("family_id"), "family_policy_version": qa.get("family_policy_version"), "context_key": qa.get("context_key"), "canonical_qa_status": canonical_status, "canonical_qa_findings": list(canonical.get("findings") or qa.get("canonical_findings") or [])}, source_hash=source_hash_value, qa_status=str(qa.get("fact_status") or qa.get("status") or "FAIL"), canonical_qa_status=canonical_status, review_status="PENDING")
            revisions.append(revision_id)
            for finding in findings or []:
                if str(finding.get("field_name") or "") in {field_name, ""}:
                    self.record_finding(revision_id, rule_id=str(finding.get("rule_id") or "UNKNOWN"), severity=str(finding.get("severity") or "HIGH"), field_name=str(finding.get("field_name") or field_name), qa_layer=str(finding.get("qa_layer") or ("CANONICAL" if finding in (canonical.get("findings") or []) else "FACT")), blocking=bool(finding.get("blocking", True)), evidence=dict(finding.get("evidence") or {}))
        return {"source_version_id": source_id, "revision_ids": revisions}

    def add_term(self, source_term: str, target_term: str, *, scope: str = "GLOBAL", approval_status: str = "PENDING", notes: str = "",
                 term_type: str = "TERM", field_scope: str | None = None, cat1_scope: str | None = None,
                 cat2_scope: str | None = None, product_type_scope: str | None = None,
                 family_scope: str | None = None,
                 context_key: str | None = None, priority: int = 0, match_mode: str = "SUBSTRING",
                 case_sensitive: bool = False, do_not_translate: bool = False, keep_original: bool = False,
                 forbidden_target: str | None = None, source: str | None = None, evidence: str | None = None,
                 approved_by: str | None = None) -> str:
        term_id = str(uuid.uuid4())
        table = "terminology_scoped_entries" if family_scope else "terminology_entries"
        batch_id = value_hash(canonical_json([source_term, target_term, scope, field_scope, cat1_scope, cat2_scope, product_type_scope, family_scope, context_key]))
        with write_transaction(self.path, operation="add_term", run_id="localization-memory",
                               batch_id=batch_id, validate_replay=True) as db:
            row = db.execute(f"""SELECT term_id FROM {table}
                WHERE source_term=? AND target_term=? AND target_language='zh' AND scope=?
                  AND COALESCE(field_scope,'')=COALESCE(?, '')
                  AND COALESCE(cat1_scope,'')=COALESCE(?, '')
                  AND COALESCE(cat2_scope,'')=COALESCE(?, '')
                  AND COALESCE(product_type_scope,'')=COALESCE(?, '')
                  AND COALESCE(family_scope,'')=COALESCE(?, '')
                  AND COALESCE(context_key,'')=COALESCE(?, '')""", (source_term, target_term, scope, field_scope, cat1_scope, cat2_scope, product_type_scope, family_scope, context_key)).fetchone()
            if row:
                return str(row[0])
            db.execute(f"""INSERT INTO {table}(term_id,source_term,target_term,scope,approval_status,notes,created_at,
                term_type,field_scope,cat1_scope,cat2_scope,product_type_scope,family_scope,context_key,priority,match_mode,
                case_sensitive,do_not_translate,keep_original,forbidden_target,source,evidence,approved_by,approved_at,updated_at)
                VALUES(?,?,?,?,?,?,?, ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (term_id, source_term, target_term, scope, approval_status, notes, _now(), term_type, field_scope, cat1_scope, cat2_scope, product_type_scope, family_scope, context_key, int(priority), match_mode, int(case_sensitive), int(do_not_translate), int(keep_original), forbidden_target, source, evidence, approved_by, _now() if approved_by else None, _now()))
        return term_id

    def add_tm(self, source_text: str, target_text: str, *, field_name: str | None = None, family_id: str | None = None, context_key: str | None = None, approval_status: str = "PENDING", match_type: str = "EXACT", normalization_version: str = "TM_NORMALIZATION_V1", source_revision_id: str | None = None) -> str:
        tm_id = str(uuid.uuid4())
        source_hash = value_hash(source_text)
        table = "translation_memory_scoped_entries" if family_id else "translation_memory_entries"
        batch_id = value_hash(canonical_json([source_hash, field_name, family_id, context_key]))
        with write_transaction(self.path, operation="add_tm", run_id="localization-memory",
                               batch_id=batch_id, validate_replay=True) as db:
            row = db.execute(f"SELECT tm_id FROM {table} WHERE source_language='es' AND target_language='zh' AND source_hash=? AND COALESCE(field_name,'')=COALESCE(?, '') AND COALESCE(family_id,'')=COALESCE(?, '') AND COALESCE(context_key,'')=COALESCE(?, '')", (source_hash, field_name, family_id, context_key)).fetchone()
            if row:
                return str(row[0])
            db.execute(f"INSERT INTO {table}(tm_id,source_language,target_language,source_text,target_text,source_hash,normalized_source_hash,match_type,normalization_version,field_name,family_id,context_key,approval_status,source_revision_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (tm_id, "es", "zh", source_text, target_text, source_hash, value_hash(normalize_memory_source(source_text)), match_type, normalization_version, field_name, family_id, context_key, approval_status, source_revision_id, _now()))
        return tm_id

    def ingest_records(self, records: Iterable[Mapping[str, Any]], *, source_run_id: str, observed_at: str) -> dict[str, int]:
        """Register only source versions and queue unresolved units.

        This is an explicit shadow operation. It never updates product facts,
        localizations, Master or dictionary files.
        """
        if not active_recovery_epoch(self.path):
            return self._ingest_records(records, source_run_id=source_run_id, observed_at=observed_at)
        result = {"source_versions": 0, "units": 0, "queue_insert_attempts": 0, "skipped": 0}
        iterator = iter(records)
        offset = 0
        while chunk := tuple(islice(iterator, 128)):
            batch_id = value_hash(canonical_json({"offset": offset, "records": chunk}))
            with write_transaction(self.path, operation="registry-ingest", run_id=source_run_id,
                                   batch_id=batch_id, validate_replay=True) as db:
                partial = self._ingest_records(chunk, source_run_id=source_run_id, observed_at=observed_at, db=db)
            for key in result:
                result[key] += partial[key]
            offset += len(chunk)
        return result

    def _ingest_records(self, records, *, source_run_id, observed_at, db=None):
        source_count = unit_count = queue_count = skipped = 0
        for record in records:
            facts = SourceFacts.from_record(record)
            if not facts.sku:
                skipped += 1
                continue
            # Preserve availability separately from normalized text. Missing
            # keys/None are unavailable evidence, not an official empty value.
            # Business display ``name`` is never a Spanish-name fallback here.
            aliases = {"name_es": (), "cat1_es": (), "cat2_es": (), "spec_es": (),
                       "desc_es": ("description_es",), "details_es": ("product_details_es",)}
            fields = {}
            for key, alternatives in aliases.items():
                present_key = next((candidate for candidate in (key, *alternatives) if candidate in record), None)
                raw_value = record.get(present_key) if present_key else None
                fields[key] = None if raw_value is None else str(raw_value).strip()
            aggregate_hash = source_hash(fields)
            stamp = record.get('_registry_observed_at', observed_at)
            if db is None:
                source_id = self.register_source(facts.sku, fields, aggregate_hash,
                                                 observed_at=stamp, source_run_id=source_run_id)
            else:
                source_id = self._register_source(db, facts.sku, fields, aggregate_hash,
                                                  observed_at=stamp, source_run_id=source_run_id)
            source_count += 1
            context = connect(self.path) if db is None else nullcontext(db)
            with context as connection:
                units = connection.execute("""SELECT u.unit_id,u.field_name,u.source_text,u.current_revision_id,
                    r.qa_status,r.canonical_qa_status,r.review_status FROM translation_units u
                    LEFT JOIN translation_revisions r ON r.revision_id=u.current_revision_id
                    WHERE u.source_version_id=?""", (source_id,)).fetchall()
                for unit in units:
                    unit_count += 1
                    allowed = record.get('_registry_allowed_fields')
                    if allowed is not None and str(unit['field_name']) not in allowed:
                        continue
                    if not str(unit["source_text"] or "").strip():
                        continue
                    # Unchanged fields with a fresh approved revision are
                    # reused and must not be re-enqueued.  Only missing,
                    # pending or changed-field units enter the worker queue.
                    if (unit["current_revision_id"]
                            and str(unit["qa_status"] or "").upper() == "PASS"
                            and str(unit["canonical_qa_status"] or "NOT_RUN").upper() in {"PASS", "NOT_REQUIRED"}
                            and str(unit["review_status"] or "").upper() in {"APPROVED", "HUMAN_REVIEWED", "LOCKED"}):
                        continue
                    canonical = {"name_es": "name", "cat1_es": "cat1", "cat2_es": "cat2", "spec_es": "spec", "desc_es": "description", "details_es": "details"}.get(str(unit["field_name"]), str(unit["field_name"]))
                    queue_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"translation:{facts.sku}:{aggregate_hash}:{canonical}"))
                    if db is not None and connection.execute(
                        "SELECT 1 FROM translation_queue WHERE queue_id=?", (queue_id,)
                    ).fetchone():
                        queue_count += 1
                        continue
                    connection.execute("INSERT OR IGNORE INTO translation_queue(queue_id,official_sku,language,source_hash,requested_fields,reason,priority,status,run_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)", (queue_id, facts.sku, "zh", aggregate_hash, canonical, "SOURCE_VERSION_NEW_OR_CHANGED", "NORMAL", "PENDING", source_run_id, _now()))
                    queue_count += 1
        return {"source_versions": source_count, "units": unit_count, "queue_insert_attempts": queue_count, "skipped": skipped}

    def approved_terms(self, *, source_terms: Iterable[str] | None = None) -> list[dict[str, Any]]:
        with connect(self.path) as db:
            if source_terms:
                terms = tuple(source_terms)
                placeholders = ",".join("?" for _ in terms)
                rows = db.execute(f"SELECT source_term,target_term,scope FROM (SELECT source_term,target_term,scope,approval_status FROM terminology_entries UNION ALL SELECT source_term,target_term,scope,approval_status FROM terminology_scoped_entries) terms WHERE approval_status='APPROVED' AND source_term IN ({placeholders})", terms).fetchall()
            else:
                rows = db.execute("SELECT source_term,target_term,scope FROM (SELECT source_term,target_term,scope,approval_status FROM terminology_entries UNION ALL SELECT source_term,target_term,scope,approval_status FROM terminology_scoped_entries) terms WHERE approval_status='APPROVED' ORDER BY source_term").fetchall()
        return [dict(row) for row in rows]

    def approved_tm(self, source_hashes: Iterable[str]) -> list[dict[str, Any]]:
        hashes = tuple(source_hashes)
        if not hashes:
            return []
        placeholders = ",".join("?" for _ in hashes)
        with connect(self.path) as db:
            rows = db.execute(f"SELECT source_text,target_text,field_name,context_key,source_hash FROM (SELECT source_text,target_text,field_name,context_key,source_hash,approval_status FROM translation_memory_entries UNION ALL SELECT source_text,target_text,field_name,context_key,source_hash,approval_status FROM translation_memory_scoped_entries) tm WHERE approval_status='APPROVED' AND source_hash IN ({placeholders})", hashes).fetchall()
        return [dict(row) for row in rows]

    def claim_queue(self, *, limit: int = 50, worker_id: str = "localization-worker", run_id: str | None = None,
                    official_skus: Iterable[str] | None = None, queue_ids: Iterable[str] | None = None) -> list[dict[str, Any]]:
        """Atomically claim pending/retry units so a worker cannot double-consume.

        Workflow V2 passes its run id so a bounded run cannot claim durable
        queue work belonging to another extraction.  The default remains
        global for the standalone translation worker.
        """
        now = _now()
        stale_before = (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat()
        claimed: list[dict[str, Any]] = []
        with write_transaction(self.path, operation="claim_queue", run_id=run_id or worker_id,
                               batch_id=str(uuid.uuid4())) as db:
            # A worker can be interrupted after claiming rows but before it
            # records a result.  Requeue only old claims so a resumed run can
            # recover them without two live workers processing the same unit.
            stale_where = "status='CLAIMED' AND claimed_at IS NOT NULL AND claimed_at<?"
            stale_params: tuple[Any, ...] = (stale_before,)
            if run_id:
                stale_where += " AND run_id=?"
                stale_params += (run_id,)
            db.execute(
                f"UPDATE translation_queue SET status='RETRY',last_error=? WHERE {stale_where}",
                ("STALE_CLAIM_RECOVERED", *stale_params),
            )
            where_parts: list[str] = []
            params_list: list[Any] = []
            if run_id:
                where_parts.append("run_id=?")
                params_list.append(run_id)
            selected_skus = tuple(sorted({str(sku).strip() for sku in (official_skus or ()) if str(sku).strip()}))
            if selected_skus:
                placeholders = ",".join("?" for _ in selected_skus)
                where_parts.append(f"official_sku IN ({placeholders})")
                params_list.extend(selected_skus)
            selected_queue_ids = tuple(dict.fromkeys(str(item).strip() for item in (queue_ids or ()) if str(item).strip()))
            if selected_queue_ids:
                placeholders = ",".join("?" for _ in selected_queue_ids)
                where_parts.append(f"queue_id IN ({placeholders})")
                params_list.extend(selected_queue_ids)
            where_parts.append("status IN ('PENDING','RETRY')")
            where = " AND ".join(where_parts)
            params = (*params_list, int(limit))
            rows = db.execute(f"SELECT queue_id,official_sku,language,source_hash,requested_fields,retry_count,run_id FROM translation_queue WHERE {where} ORDER BY CASE priority WHEN 'HIGH' THEN 0 WHEN 'NORMAL' THEN 1 ELSE 2 END,created_at LIMIT ?", params).fetchall()
            for row in rows:
                cur = db.execute("UPDATE translation_queue SET status='CLAIMED',claimed_at=?,last_error=? WHERE queue_id=? AND status IN ('PENDING','RETRY')", (now, worker_id, row[0]))
                if cur.rowcount == 1:
                    claimed.append(dict(row))
        return claimed

    def complete_queue(self, queue_id: str) -> bool:
        with write_transaction(self.path, operation="complete_queue", run_id=queue_id,
                               batch_id=str(uuid.uuid4())) as db:
            cur = db.execute("UPDATE translation_queue SET status='COMPLETED',completed_at=? WHERE queue_id=? AND status='CLAIMED'", (_now(), queue_id))
            return cur.rowcount == 1

    def fail_queue(self, queue_id: str, error: str, *, retry: bool = True, max_retries: int = 3) -> bool:
        with write_transaction(self.path, operation="fail_queue", run_id=queue_id,
                               batch_id=str(uuid.uuid4())) as db:
            row = db.execute("SELECT retry_count FROM translation_queue WHERE queue_id=? AND status='CLAIMED'", (queue_id,)).fetchone()
            if not row:
                return False
            count = int(row[0] or 0) + 1
            status = "RETRY" if retry and count <= max_retries else "FAILED"
            cur = db.execute("UPDATE translation_queue SET status=?,retry_count=?,last_error=? WHERE queue_id=? AND status='CLAIMED'", (status, count, str(error)[:1000], queue_id))
            return cur.rowcount == 1

    def block_queue(self, queue_id: str, error: str) -> bool:
        """Terminally block a queue item after a deterministic QA blocker."""
        with write_transaction(self.path, operation="block_queue", run_id=queue_id,
                               batch_id=str(uuid.uuid4())) as db:
            cur = db.execute("UPDATE translation_queue SET status='BLOCKED',last_error=? WHERE queue_id=? AND status='CLAIMED'", (str(error)[:1000], queue_id))
            return cur.rowcount == 1

    def requeue_blocked(self, queue_ids: Iterable[str], *, reason: str = "QA_RULE_REFRESH") -> int:
        """Reopen an explicitly selected blocked batch after a rule fix."""
        ids = tuple(dict.fromkeys(str(item).strip() for item in queue_ids if str(item).strip()))
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        with write_transaction(self.path, operation="requeue_blocked", run_id="selected-queue",
                               batch_id=str(uuid.uuid4())) as db:
            cur = db.execute(
                f"UPDATE translation_queue SET status='RETRY',last_error=? WHERE queue_id IN ({placeholders}) AND status='BLOCKED'",
                (str(reason)[:1000], *ids),
            )
            return int(cur.rowcount)

    def queue_status(self) -> dict[str, int]:
        with connect(self.path) as db:
            return {str(row[0]): int(row[1]) for row in db.execute("SELECT status,COUNT(*) FROM translation_queue GROUP BY status").fetchall()}
