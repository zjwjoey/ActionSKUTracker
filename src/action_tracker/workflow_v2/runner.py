"""Resumable Workflow V2 orchestration.

The runner owns stage boundaries and state only.  Existing collectors, writers,
registry and export implementations remain injectable adapters; this keeps the
development path safe for fixtures and makes the fact/translation boundary
explicit.
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import shutil
import sqlite3
from dataclasses import asdict
from pathlib import Path
from typing import Any, Iterable, Mapping

from .context import new_context, run_directory
from .contracts import (DEPENDENCY_BLOCKING, DEPENDENCY_SATISFIED,
                        STAGES, STAGE_DEPENDENCIES, StageResult, WorkflowBlocker,
                        WorkflowContext, WorkflowResult)
from .export_audit import audit_es, audit_parity, audit_zh, export_readiness
from .source_audit import audit_source_records, source_clean_and_reaudit


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    os.replace(temporary, path)


def _write_csv(path: Path, rows: Iterable[Mapping[str, Any]]) -> None:
    values = [dict(row) for row in rows]
    fields = sorted({key for row in values for key in row}) or ["value"]
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader(); writer.writerows(values)


def _state_payload(context: WorkflowContext, stages: Mapping[str, StageResult], state: str, report: Mapping[str, Any]) -> dict[str, Any]:
    return {"workflow_run_id": context.workflow_run_id, "business_date": context.business_date,
            "context": context.as_dict(), "state": state,
            "stages": {key: {"status": value.status, "details": dict(value.details), "error_code": value.error_code,
                             "retryable": value.retryable} for key, value in stages.items()}, "report": dict(report)}


class WorkflowV2Runner:
    def __init__(self, *, root: Path, context: WorkflowContext, records: list[dict[str, Any]] | None = None,
                 expected_skus: Iterable[str] | None = None, expected_new_skus: Iterable[str] | None = None,
                 expected_reappeared_skus: Iterable[str] | None = None, provider: Any = None,
                 approved: Mapping[str, Mapping[str, str]] | None = None, auto_translation: bool = False,
                 auto_policy: bool = False, auto_export: bool = False, apply_enabled: bool = False,
                 dry_run: bool = False, production_apply: bool = False, production_mode: bool = False,
                 temp_db: Path | None = None,
                 cfg: Mapping[str, Any] | None = None, detail_adapter: Any = None,
                 extraction_adapter: Any = None, allow_high_risk_auto_approval: bool = False):
        self.root = Path(root); self.context = context; self.directory = run_directory(self.root, context)
        self.records = records
        self.expected_skus = set(str(item) for item in (expected_skus or ()))
        self.expected_new_skus = set(str(item) for item in (expected_new_skus or ()))
        self.expected_reappeared_skus = set(str(item) for item in (expected_reappeared_skus or ()))
        self.provider = provider; self.approved = approved or {}
        self.auto_translation = auto_translation; self.auto_policy = auto_policy; self.auto_export = auto_export
        self.apply_enabled = apply_enabled; self.dry_run = dry_run
        self.production_apply = production_apply
        self.production_mode = production_mode
        self.production_primary = bool(production_apply or production_mode)
        self.temp_db = Path(temp_db) if temp_db else self.directory / "workflow_v2.sqlite3"
        self.cfg = dict(cfg or {})
        if not self.context.config_evidence:
            self.context.config_evidence = dict(self.cfg.get("_config_evidence") or {})
        self.detail_adapter = detail_adapter
        self.extraction_adapter = extraction_adapter
        self.allow_high_risk_auto_approval = bool(allow_high_risk_auto_approval)
        self.context.database_path = str(self.temp_db)
        self.translation_runtime = None
        self.stages: dict[str, StageResult] = {}; self.report: dict[str, Any] = {}
        self.translation_plan: list[Any] = []; self.translation_results: list[dict[str, Any]] = []; self.policy_results: list[dict[str, Any]] = []
        self.es_projection: list[dict[str, Any]] = []; self.zh_projection: list[dict[str, Any]] = []
        self.final_zh_rows_hash: str | None = None
        self.final_zh_repair_audit: dict[str, Any] = {}
        self.source_readiness: dict[str, Any] = {}

    def run(self, *, resume: bool = False) -> WorkflowResult:
        if not self.production_primary:
            return self._run(resume=resume)
        from ..services.runtime import RunLock
        from ..database.integration import latest_commit_id
        state_dir = Path((self.cfg.get('paths') or {}).get('state') or Path(self.cfg.get('project_root') or self.root) / 'runtime' / 'state')
        self._production_lock = RunLock(state_dir)
        self._production_lock.acquire(self.context.workflow_run_id, command='data-update-v2')
        try:
            self._expected_primary_head = latest_commit_id(self.temp_db)
            return self._run(resume=resume)
        finally:
            self._production_lock.release()

    def _assert_primary_head(self) -> None:
        if self.production_primary:
            from ..database.integration import latest_commit_id
            if latest_commit_id(self.temp_db) != self._expected_primary_head:
                raise ValueError('BASELINE_CHANGED_BEFORE_WORKFLOW_WRITE')

    def _run(self, *, resume: bool = False) -> WorkflowResult:
        state_path = self.directory / "workflow_state.json"
        if resume and not state_path.exists():
            candidates = sorted(self.root.glob(f"*/{self.context.workflow_run_id}")) if self.root.exists() else []
            candidates = [path for path in candidates if (path / "workflow_state.json").exists()]
            if not candidates:
                raise ValueError("WORKFLOW_RUN_NOT_FOUND")
            if len(candidates) > 1:
                raise ValueError("WORKFLOW_RUN_AMBIGUOUS")
            self.directory = candidates[0]
            state_path = self.directory / "workflow_state.json"
        if resume and state_path.exists():
            prior = json.loads(state_path.read_text(encoding="utf-8"))
            if self.production_primary and (prior.get('business_date') != self.context.business_date or prior.get('workflow_run_id') != self.context.workflow_run_id):
                raise ValueError('WORKFLOW_RESUME_IDENTITY_MISMATCH')
            prior_evidence = dict((prior.get("context") or {}).get("config_evidence") or {})
            current_hash = str((self.context.config_evidence or {}).get("effective_config_hash") or "")
            prior_hash = str(prior_evidence.get("effective_config_hash") or "")
            if prior_hash and current_hash and prior_hash != current_hash:
                raise ValueError("CONFIG_CHANGED_SINCE_RUN")
            if prior.get("context"):
                self.context = WorkflowContext.from_dict(prior["context"])
                if self.context.database_path:
                    self.temp_db = Path(self.context.database_path)
            self.stages = {key: StageResult(value.get("status", "PASS"), value.get("details", {}), value.get("error_code"), bool(value.get("retryable"))) for key, value in (prior.get("stages") or {}).items()}
            self.report.update(prior.get("report") or {})
            self.source_readiness = self._load_json_artifact("source_readiness.json", {})
            if self.records is None and (self.directory / "records.json").exists(): self.records = json.loads((self.directory / "records.json").read_text(encoding="utf-8"))
            self._restore_artifacts()
            if self.production_primary:
                bound_head = self.context.localization_commit_id or self.context.source_commit_id
                if bound_head and bound_head != self._expected_primary_head:
                    raise ValueError('BASELINE_CHANGED_BEFORE_WORKFLOW_RESUME')
            self._prepare_translation_resume_recovery()
        self._persist_state("RUN_START")
        self._stage("PREFLIGHT", self._preflight)
        self._stage("BACKUP", self._backup)
        self._stage("EXTRACT", self._extract)
        self._stage("SOURCE_AUDIT", self._source_audit)
        self._stage("SOURCE_CLEAN", self._source_clean)
        self._stage("SOURCE_REAUDIT", self._source_reaudit)
        self._stage("FACT_COMMIT", self._fact_commit)
        self._stage("DETAIL_PLAN", self._detail_plan)
        self._stage("DETAIL_ENRICH", self._detail_enrich)
        self._stage("TRANSLATION_SOURCE_AUDIT", self._translation_source_audit)
        self._stage("REGISTRY_INGEST", self._registry_ingest)
        self._stage("TRANSLATION_PLAN", self._translation_plan)
        self._stage("QWEN_TRANSLATE", self._qwen_translate)
        self._stage("TRANSLATION_QA", self._translation_qa)
        self._stage("TRANSLATION_POLICY", self._translation_policy)
        self._stage("TRANSLATION_APPLY", self._translation_apply)
        self._stage("EXPORT_AUDIT", self._export_audit)
        self._stage("EXPORT_WRITE", self._export_write)
        state = self._final_state()
        self.report.update({"Business Date": self.context.business_date, "Fact commit ID": self.context.source_commit_id,
                            "Translation queued": len(self.translation_plan), "Qwen called": self.stages.get("QWEN_TRANSLATE", StageResult()).details.get("provider_calls", 0),
                            "Translation completed": sum(1 for item in self.translation_results if item.get("status") == "PASS"),
                            "Export ready": self.context.export_ready, "presence_state": "PASS" if self.context.presence_ready else "BLOCKED",
                            "fact_state": "PASS" if self.context.fact_ready else "FACT_REFRESH_NOT_READY",
                            "translation_state": "PASS" if self.context.translation_ready else ("REVIEW_REQUIRED" if self.context.review_required else ("PENDING" if self.context.translation_pending else "BLOCKED")),
                            "localization_state": "PASS" if self.context.localization_commit_id else "PENDING",
                            "export_state": "PASS" if self.context.export_ready else ("PENDING" if self.context.export_pending else "BLOCKED"),
                            "workflow_run_id": self.context.workflow_run_id,
                            "business_date": self.context.business_date,
                            "source_commit_id": self.context.source_commit_id,
                            "production_mode": self.context.production_mode,
                            "production_apply": self.context.production_apply,
                            "config_evidence": dict(self.context.config_evidence or {}),
                            "translation_batch_limit": int((self.cfg.get("workflow_v2") or {}).get("translation_batch_limit", 50) or 50),
                            "processed_units": sum(1 for item in self.translation_results if item.get("status") == "PASS"),
                            "remaining_units": max(0, len(self.translation_plan) - sum(1 for item in self.translation_results if item.get("status") == "PASS")),
                            "review_required": self.context.review_required,
                            "localization_apply": "enabled" if self.production_apply else "disabled",
                            "export_publish": "enabled" if self.production_apply and self.auto_export else "disabled",
                            "FINAL_STATUS": state})
        self._stage("REPORT", lambda: StageResult("PASS", self.report))
        payload = _state_payload(self.context, self.stages, state, self.report)
        _write_json(state_path, payload); _write_json(self.directory / "workflow_manifest.json", {"workflow_run_id": self.context.workflow_run_id, "business_date": self.context.business_date, "stages": list(STAGES)})
        _write_json(self.directory / "workflow_report.json", payload)
        return WorkflowResult(self.context, state, self.stages, self.report)

    def _stage(self, name: str, fn) -> None:
        if name != "REPORT" and name in self.stages and self.stages[name].status == "PASS": return
        dependencies = STAGE_DEPENDENCIES.get(name, ())
        failed = [dep for dep in dependencies if self.stages.get(dep) and self.stages[dep].status in DEPENDENCY_BLOCKING]
        if failed:
            result = StageResult("BLOCKED_BY_DEPENDENCY", {"dependencies": failed}, "DEPENDENCY_BLOCKED")
            self._record_blocker(name, result)
            self.stages[name] = result
            self._persist_state(name)
            return
        self._persist_state(name, start=True)
        try:
            if self.production_primary:
                self._production_lock.heartbeat()
                self._assert_primary_head()
            result = fn()
            if self.production_primary and name == 'TRANSLATION_APPLY' and result.status == 'PASS':
                from ..database.integration import latest_commit_id
                self._expected_primary_head = latest_commit_id(self.temp_db)
        except Exception as exc: result = StageResult("FAILED", {"error": str(exc)}, type(exc).__name__)
        self.stages[name] = result
        if result.status in DEPENDENCY_SATISFIED:
            # A retry that really passes clears only the originating stage's
            # blocker.  Dependency blockers remain until their own stage is
            # retried and succeeds.
            self.context.blockers = [item for item in self.context.blockers if item.stage != name]
        if result.status in DEPENDENCY_BLOCKING: self._record_blocker(name, result)
        self._persist_state(name)

    def _prepare_translation_resume_recovery(self) -> None:
        """Re-run only this workflow's translation plan and tail when work exists.

        A deterministic QA-rule correction can explicitly requeue selected
        items through ``LocalizationRegistry.requeue_blocked``.  Resuming the
        workflow must then run the Qwen/QA/apply tail again; otherwise the
        persisted prior ``QWEN_TRANSLATE=PASS`` stage would hide the newly
        retryable rows.  The query is bounded to this workflow run and never
        consumes historical queue work.
        """
        if not self.temp_db.exists():
            return
        try:
            from ..database.connection import connect
            with connect(self.temp_db) as db:
                rows = db.execute(
                    "SELECT queue_id,official_sku,requested_fields,status FROM translation_queue "
                    "WHERE run_id=? AND status IN ('PENDING','RETRY','CLAIMED') ORDER BY created_at",
                    (self._translation_source_run_id(),),
                ).fetchall()
        except sqlite3.OperationalError:
            return
        if not rows:
            return
        recovery = {
            "reason": ("RUN_SCOPED_INCOMPLETE_TRANSLATION_WORK" if any(str(row[3]) == "CLAIMED" for row in rows)
                       else "RUN_SCOPED_REQUEUED_TRANSLATION_WORK"),
            "queue_ids": [str(row[0]) for row in rows],
            "skus": sorted({str(row[1]) for row in rows}),
            "fields": sorted({str(row[2]) for row in rows}),
            "statuses": sorted({str(row[3]) for row in rows}),
        }
        _write_json(self.directory / "translation_resume_recovery.json", recovery)
        # Preserve all fact/source stages.  Only work that derives from the
        # selected translation queues is invalidated for an actual retry.
        for stage in (
            "TRANSLATION_PLAN", "QWEN_TRANSLATE", "TRANSLATION_QA", "TRANSLATION_POLICY",
            "TRANSLATION_APPLY", "EXPORT_AUDIT", "EXPORT_WRITE",
        ):
            self.stages.pop(stage, None)
        self.context.translation_ready = False
        self.context.translation_pending = True
        self.context.export_ready = False
        self.context.export_pending = True
        self.report["translation_resume_recovery"] = recovery

    def _record_blocker(self, stage: str, result: StageResult) -> None:
        blocker = WorkflowBlocker(stage=stage, code=result.error_code or result.status, details=dict(result.details))
        existing = {json.dumps(item.as_dict(), sort_keys=True, default=str) for item in self.context.blockers}
        if json.dumps(blocker.as_dict(), sort_keys=True, default=str) not in existing:
            self.context.blockers.append(blocker)
        self.report.setdefault("blockers", []).append(blocker.as_dict())

    def _persist_state(self, stage: str, *, start: bool = False) -> None:
        state = "RUNNING" if start else self._final_state() if self.stages else "RUNNING"
        payload = _state_payload(self.context, self.stages, state, {**self.report, "last_stage": stage, "stage_phase": "START" if start else "END"})
        _write_json(self.directory / "workflow_state.json", payload)

    def _restore_artifacts(self) -> None:
        def load_json(name: str, default):
            path = self.directory / name
            if not path.exists(): return default
            try: return json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError): return default
        self.translation_results = load_json("translation_result.json", self.translation_results) or self.translation_results
        self.policy_results = load_json("translation_policy.json", self.policy_results) or self.policy_results
        plans = load_json("translation_plan.json", [])
        if plans:
            self.translation_plan = list(plans)

    def _load_json_artifact(self, name: str, default: Any) -> Any:
        path = self.directory / name
        if not path.exists():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return default

    def _runtime_cfg(self) -> dict[str, Any]:
        cfg = dict(self.cfg)
        cfg.setdefault("project_root", str(self.root))
        cfg.setdefault("paths", {})
        cfg.setdefault("localization", {"ai": {"enabled": False}})
        cfg.setdefault("storage", {})
        cfg["storage"] = {**dict(cfg.get("storage") or {}), "db_path": str(self.temp_db)}
        return cfg

    def _export_source_run_id(self) -> str:
        """Return the commit-head run consumed by the existing exporter.

        A localization Apply creates its own immutable commit after the fact
        commit.  Exporting with the earlier workflow run id makes
        ``resolve_formal_source`` reject the temporary SQLite database as a
        stale head.  Resolve the run id from the recorded localization commit
        so the exporter reads the exact, current canary projection.
        """
        if self.production_primary and not self.context.localization_commit_id:
            return str(self.context.collection_run_id or self.context.workflow_run_id)
        if not self.context.localization_commit_id or not self.temp_db.exists():
            return self.context.workflow_run_id
        try:
            with sqlite3.connect(self.temp_db) as db:
                row = db.execute(
                    "SELECT run_id FROM commit_batches WHERE commit_id=? AND status='COMMITTED'",
                    (self.context.localization_commit_id,),
                ).fetchone()
            return str(row[0]) if row and row[0] else self.context.workflow_run_id
        except sqlite3.OperationalError:
            return self.context.workflow_run_id

    def _records_with_preserved_es(self) -> list[dict[str, Any]]:
        """Keep reliable ES fields when a detail page is still pending.

        Listing facts and detail facts arrive through different contracts.  An
        empty detail field in today's observation is therefore not permission
        to erase yesterday's committed Spanish detail or its translation
        source.  The merge is read-only and is scoped to the isolated canary
        database.
        """
        existing: dict[str, dict[str, Any]] = {}
        if self.temp_db.exists():
            try:
                with sqlite3.connect(self.temp_db) as db:
                    rows = db.execute(
                        "SELECT official_sku,name,cat1,cat2,spec,description,details "
                        "FROM product_localizations WHERE language='es'"
                    ).fetchall()
                existing = {
                    str(row[0]): {
                        "name_es": row[1], "cat1_es": row[2], "cat2_es": row[3],
                        "spec_es": row[4], "desc_es": row[5], "details_es": row[6],
                    }
                    for row in rows
                }
            except sqlite3.OperationalError:
                existing = {}
        fields = ("name_es", "cat1_es", "cat2_es", "spec_es", "desc_es", "details_es")
        merged: list[dict[str, Any]] = []
        for row in self.records or []:
            item = dict(row)
            prior = existing.get(str(item.get("sku") or item.get("official_sku") or ""), {})
            for field in fields:
                if item.get(field) in (None, "") and prior.get(field) not in (None, ""):
                    item[field] = prior[field]
            merged.append(item)
        return merged

    def _records_for_registry(self) -> list[dict[str, Any]]:
        """Build translation input from fields ready in *this* observation.

        ``_records_with_preserved_es`` is intentionally used by fact commit so
        a pending detail page cannot erase a previously committed source.  It
        must not also be used as translation input: a missing current fact
        (for example ``name_es``) would otherwise be silently restored and
        sent to the provider.  Registry ingestion receives the preserved row
        only for persistence, while fields that are not ready in the current
        source are omitted from the translation source version.
        """
        if self.production_primary:
            return [dict(row) for row in self.records or []]
        merged = self._records_with_preserved_es()
        missing = {
            (str(item.get("sku") or ""), str(item.get("field") or ""))
            for item in self.source_readiness.get("fact_missing_required", [])
        }
        pending_detail = {
            (str(item.get("sku") or ""), str(item.get("field") or ""))
            for item in self.stages.get("TRANSLATION_SOURCE_AUDIT", StageResult()).details.get("pending_fields", [])
        }
        for item in merged:
            sku = str(item.get("sku") or item.get("official_sku") or "")
            for field in ("name_es", "cat1_es", "cat2_es", "spec_es", "desc_es", "details_es"):
                if (sku, field) in missing or (sku, field) in pending_detail:
                    item[field] = None
        return merged

    def _preflight(self) -> StageResult:
        options = dict(self.cfg.get("workflow_v2") or {})
        ai = dict((self.cfg.get("localization") or {}).get("ai") or {})
        configured_qwen = str(ai.get("provider") or "").casefold() in {"qwen_mt", "qwen-mt", "qwen_mt_flash"}
        return StageResult("PASS", {"workflow_enabled": bool(options.get("enabled", False)), "workflow_v2": True,
                                     "auto_translation": self.auto_translation, "provider": ai.get("provider", "fake" if self.provider else "disabled"),
                                     "model": ai.get("model", getattr(self.provider, "model", "")), "auto_policy": self.auto_policy,
                                     "auto_export": self.auto_export, "production_apply": self.production_apply,
                                     "business_date": self.context.business_date, "database_path": str(self.temp_db),
                                     "config_evidence": dict(self.context.config_evidence or {}),
                                     "production_mode": self.context.production_mode,
                                     "real_qwen": bool(self.provider is None and self.auto_translation and ai.get("enabled") and configured_qwen),
                                     "production_primary": self.production_primary})
    def _backup(self) -> StageResult:
        if not self.production_primary:
            return StageResult("PASS", {"mode": "fixture_or_external_adapter", "production_primary_modified": False})
        # A production-targeted run must leave a verified rollback artifact
        # before the first write.  The backup API reopens the copy and checks
        # integrity, foreign keys and database identity; a plain file copy is
        # not sufficient for a live SQLite database.
        from ..operations.backup import backup_sqlite
        from ..operations.batch_staging import managed_recovery_receipt
        backup_root = Path((self.cfg.get("paths") or {}).get("backups") or self.root / "backups")
        backup_path = backup_root / "workflow_v2" / self.context.business_date / f"{self.context.workflow_run_id}.sqlite3"
        try:
            evidence = managed_recovery_receipt(self.cfg, self.temp_db)
            if evidence is None:
                if (self.cfg.get("sqlite_backup_v1") or {}).get("exact_daily_replay") is True:
                    from ..operations.storage_foundation import StorageError
                    raise StorageError("EXACT_DAILY_REPLAY_REQUIRES_MANAGED_BACKUP")
                evidence = backup_sqlite(self.temp_db, backup_path, run_id=self.context.workflow_run_id)
        except Exception as exc:
            return StageResult("BLOCKED", {"reason": "PRODUCTION_BACKUP_FAILED", "error": str(exc)}, "PRODUCTION_BACKUP_FAILED")
        _write_json(self.directory / "production_backup.json", evidence)
        return StageResult("PASS", {"mode": "production_primary", "production_primary_modified": False, **evidence})
    def _extract(self) -> StageResult:
        adapter = self.extraction_adapter
        if self.records is None:
            adapter = adapter or self._default_extraction_adapter
            try:
                extracted = adapter(cfg=self.cfg, business_date=self.context.business_date,
                                    workflow_run_id=self.context.workflow_run_id)
            except Exception as exc:
                if "EXTRACTION_BUSINESS_DATE_MISMATCH" in str(exc):
                    return StageResult("BLOCKED", {"reason": "EXTRACTION_BUSINESS_DATE_MISMATCH", "error": str(exc)}, "EXTRACTION_BUSINESS_DATE_MISMATCH")
                return StageResult("BLOCKED", {"reason": "EXTRACTION_ADAPTER_FAILED", "error": str(exc)}, "EXTRACTION_ADAPTER_FAILED")
            metadata = dict(extracted) if isinstance(extracted, Mapping) else {}
            extracted_date = metadata.get("business_date") or metadata.get("observation_date")
            if extracted_date and str(extracted_date) != self.context.business_date:
                return StageResult("BLOCKED", {"expected": self.context.business_date, "actual": str(extracted_date)}, "EXTRACTION_BUSINESS_DATE_MISMATCH")
            candidate_records = metadata.get("records") if metadata else extracted
            if not isinstance(candidate_records, list):
                return StageResult("BLOCKED", {"reason": "EXTRACTION_RECORDS_INVALID"}, "EXTRACTION_RECORDS_INVALID")
            self.records = [dict(row) for row in candidate_records]
            if metadata.get("authoritative_skus") is not None:
                self.expected_skus = {str(item) for item in metadata["authoritative_skus"]}
            if metadata.get("expected_new_skus") is not None:
                self.expected_new_skus = {str(item) for item in metadata["expected_new_skus"]}
            if metadata.get("expected_reappeared_skus") is not None:
                self.expected_reappeared_skus = {str(item) for item in metadata["expected_reappeared_skus"]}
            extraction_run_id = str(metadata.get("extraction_run_id") or "")
            if extraction_run_id:
                self.context.extraction_run_id = extraction_run_id
            collection_run_id = str(metadata.get("collection_run_id") or "")
            if collection_run_id:
                self.context.collection_run_id = collection_run_id
            self.context.parent_workflow_run_id = str(metadata.get("parent_workflow_run_id") or self.context.workflow_run_id)
        if self.records is None:
            return StageResult("BLOCKED", {"reason": "NO_EXTRACTION_ADAPTER_OR_FIXTURE"}, "EXTRACTION_NOT_CONFIGURED")
        self.records = [dict(row) for row in self.records]; _write_json(self.directory / "records.json", self.records)
        self.context.authoritative_skus = self.expected_skus or {str(row.get("sku") or row.get("official_sku") or "") for row in self.records}
        self.context.new_skus = self.expected_new_skus; self.context.reappeared_skus = self.expected_reappeared_skus
        self.context.extraction_run_id = self.context.extraction_run_id or self.context.workflow_run_id
        self.context.source_snapshot = str(self.directory / "records.json")
        return StageResult("PASS", {"extracted_skus": len(self.records), "authoritative_skus": len(self.context.authoritative_skus)})

    def _default_extraction_adapter(self, *, cfg: Mapping[str, Any], business_date: str,
                                    workflow_run_id: str) -> dict[str, Any]:
        """Run the established daily collector in read-only snapshot mode.

        Workflow V2 no longer requires callers to manufacture a fixture.  The
        collector remains the single browser/listing/detail implementation;
        this adapter only reads its dry-run snapshot and hands records to the
        isolated V2 stages.
        """
        if self.production_primary:
            from .fact_adapter import load_committed_daily_source
            return load_committed_daily_source(cfg, business_date=business_date)
        from ..orchestrator.daily import run_daily

        result = run_daily(
            dict(cfg), dry_run=True, fetch_details=True,
            business_date=business_date, workflow_run_id=workflow_run_id,
        )
        extracted_date = result.get("business_date") or result.get("run_date") or (result.get("run_report") or {}).get("run_date")
        if str(extracted_date or "") != str(business_date):
            raise ValueError(f"EXTRACTION_BUSINESS_DATE_MISMATCH: expected={business_date} actual={extracted_date}")
        snapshot_dir = Path(str(result.get("snapshot_dir") or ""))
        records_path = snapshot_dir / "products_normalized.csv"
        if not records_path.exists():
            raise FileNotFoundError(f"EXTRACTION_SNAPSHOT_MISSING: {records_path}")
        with records_path.open("r", encoding="utf-8-sig", newline="") as handle:
            records = list(csv.DictReader(handle))
        delta_path = snapshot_dir / "sku_delta.csv"
        delta = []
        if delta_path.exists():
            with delta_path.open("r", encoding="utf-8-sig", newline="") as handle:
                delta = list(csv.DictReader(handle))
        return {
            "records": records,
            "authoritative_skus": [str(row.get("sku") or "") for row in records if row.get("sku")],
            "expected_new_skus": [str(row.get("sku") or "") for row in delta if str(row.get("status") or "").upper() == "NEW"],
            "expected_reappeared_skus": [str(row.get("sku") or "") for row in delta if str(row.get("status") or "").upper() == "REAPPEARED"],
            "extraction_run_id": str(result.get("run_id") or workflow_run_id),
            "collection_run_id": str(result.get("collection_run_id") or result.get("run_id") or workflow_run_id),
            "parent_workflow_run_id": workflow_run_id,
            "business_date": str(extracted_date),
            "snapshot": str(snapshot_dir),
        }
    def _source_audit(self) -> StageResult:
        result = audit_source_records(self.records or [], authoritative_skus=self.context.authoritative_skus, expected_new_skus=self.context.new_skus, expected_reappeared_skus=self.context.reappeared_skus)
        self.source_readiness = result
        _write_json(self.directory / "source_readiness.json", result); _write_csv(self.directory / "source_field_audit.csv", result["field_statuses"])
        return StageResult("PASS" if result["source_ready"] else "BLOCKED", result, "SOURCE_QA_FAILED" if not result["source_ready"] else None)
    def _source_clean(self) -> StageResult:
        prior = self.stages.get("SOURCE_AUDIT")
        if prior and prior.status != "PASS": return StageResult("BLOCKED_BY_DEPENDENCY", {"reason": "SOURCE_AUDIT_NOT_READY"}, "DEPENDENCY_BLOCKED")
        cleaned, audits, result = source_clean_and_reaudit(self.records or [], authoritative_skus=self.context.authoritative_skus, expected_new_skus=self.context.new_skus, expected_reappeared_skus=self.context.reappeared_skus)
        self.records = cleaned; _write_csv(self.directory / "source_cleaning_audit.csv", audits)
        return StageResult("PASS" if result["source_ready"] else "BLOCKED", {"cleaned_fields": sum(1 for row in audits if row.get("changed")), "blocked": result.get("cleaning_blocked_count", 0)}, "SOURCE_CLEANING_BLOCKED" if not result["source_ready"] else None)
    def _source_reaudit(self) -> StageResult:
        result = audit_source_records(self.records or [], authoritative_skus=self.context.authoritative_skus, expected_new_skus=self.context.new_skus, expected_reappeared_skus=self.context.reappeared_skus)
        self.source_readiness = result
        self.context.source_ready = bool(result["source_ready"]); self.context.presence_ready = bool(result.get("presence_ready")); self.context.fact_ready = bool(result.get("fact_ready")); _write_json(self.directory / "source_readiness.json", result)
        return StageResult("PASS" if self.context.source_ready else "BLOCKED", result, "SOURCE_REAUDIT_FAILED" if not self.context.source_ready else None)
    def _fact_commit(self) -> StageResult:
        if not self.context.source_ready: return StageResult("BLOCKED", {"reason": "SOURCE_NOT_READY"}, "SOURCE_NOT_READY")
        if self.production_primary and not self.temp_db.exists():
            return StageResult("BLOCKED", {"reason": "PRODUCTION_PRIMARY_MISSING", "database": str(self.temp_db)}, "PRODUCTION_PRIMARY_MISSING")
        if self.production_primary:
            from .fact_adapter import load_committed_daily_source
            from ..exporting.service import canonical_source_hash
            try:
                source = load_committed_daily_source(self.cfg, business_date=self.context.business_date)
                self._assert_primary_head()
                if canonical_source_hash(self.records or []) != canonical_source_hash(source['records']):
                    raise ValueError('WORKFLOW_V2_FACTS_DIFFER_FROM_COMMITTED_DAILY')
            except Exception as exc:
                return StageResult('BLOCKED', {'reason': str(exc), 'fact_write_attempts': 0}, 'WORKFLOW_V2_FORMAL_FACT_COMMIT_FORBIDDEN')
            self.context.collection_run_id = source['collection_run_id']
            self.context.extraction_run_id = source['extraction_run_id']
            self.context.source_commit_id = source['primary_head']
            return StageResult('PASS', {'state': 'VERIFIED_DAILY_FACT_COMMIT_REUSED',
                'commit_id': source['fact_commit_id'], 'base_commit_id': source['primary_head'],
                'collection_run_id': source['collection_run_id'], 'fact_write_attempts': 0,
                'collection_quality': 'PASS', 'fact_ready': self.context.fact_ready})
        from ..database.production import CommitBundle, ProductionWriter
        from ..services.hashing import localization_field_source_hashes, localization_source_hash
        self.temp_db.parent.mkdir(parents=True, exist_ok=True)
        fact_issues = {(str(item.get("sku") or ""), str(item.get("field") or ""))
                       for item in self.source_readiness.get("fact_missing_required", [])}
        products_list: list[dict[str, Any]] = []
        for row in self.records or []:
            item = dict(row)
            sku = str(item.get("sku") or item.get("official_sku") or "")
            if any((sku, field) in fact_issues for field in ("name_es", "cat1_es", "product_url", "current_price")):
                # Presence can still be committed, but a partial listing must
                # not overwrite an existing reliable fact with empty values.
                item["_historical_minimal"] = True
            products_list.append(item)
        products = tuple(products_list)
        observations = tuple({"run_id": self.context.workflow_run_id, "sku": str(row.get("sku") or row.get("official_sku") or ""), "observation_date": self.context.business_date, "presence_state": "PRESENT", "observation_complete": True, "absence_capable": True} for row in products)
        localization = []
        source_versions = []
        commit_records = self._records_with_preserved_es()
        commit_by_sku = {str(row.get("sku") or row.get("official_sku") or ""): row for row in commit_records}
        for row in products:
            sku = str(row.get("sku") or row.get("official_sku") or "")
            if row.get("_historical_minimal"):
                continue
            source_row = commit_by_sku.get(sku, row)
            source_binding = {
                "name_es": source_row.get("name_es"), "cat1_es": source_row.get("cat1_es"),
                "cat2_es": source_row.get("cat2_es"), "spec_es": source_row.get("spec_es"),
                "desc_es": source_row.get("desc_es"), "details_es": source_row.get("details_es"),
            }
            aggregate_source_hash = localization_source_hash(source_binding)
            field_source_hashes = localization_field_source_hashes(source_binding)
            localization.append({"sku": sku, "language": "es", "name": source_row.get("name_es", ""), "cat1": source_row.get("cat1_es", ""), "cat2": source_row.get("cat2_es", ""), "spec": source_row.get("spec_es", ""), "description": source_row.get("desc_es", ""), "details": source_row.get("details_es", ""), "source": "OFFICIAL_FACT", "review_status": "VERIFIED", "source_hash": aggregate_source_hash, **{f"{field}_source_hash": value for field, value in field_source_hashes.items()}})
            localization.append({"sku": sku, "language": "zh", "name": "", "cat1": "", "cat2": "", "spec": "", "description": "", "details": "", "source": "PENDING", "review_status": "PENDING", "freshness_status": "PENDING", "source_hash": aggregate_source_hash, **{f"{field}_source_hash": value for field, value in field_source_hashes.items()}, **{f"{field}_freshness_status": "PENDING" for field in field_source_hashes}})
            source_versions.append({"sku": sku, "run_id": self.context.workflow_run_id, "observed_at": self.context.business_date, "source_name": "workflow_v2", "facts": {"name": {"raw": source_row.get("name_es"), "normalized": source_row.get("name_es")}, "cat1": {"raw": source_row.get("cat1_es"), "normalized": source_row.get("cat1_es")}, "cat2": {"raw": source_row.get("cat2_es"), "normalized": source_row.get("cat2_es")}, "spec": {"raw": source_row.get("spec_es"), "normalized": source_row.get("spec_es")}, "description": {"raw": source_row.get("desc_es"), "normalized": source_row.get("desc_es")}, "details": {"raw": source_row.get("details_es"), "normalized": source_row.get("details_es")}}})
        bundle = CommitBundle(run_id=self.context.workflow_run_id, observation_date=self.context.business_date, qa_state="PASS", current_products=products, localization_updates=tuple(localization), source_fact_versions=tuple(source_versions), observations=observations, run_record={"dry_run": False, "run_id": self.context.workflow_run_id}, requires_collection_integrity=False)
        self.context.source_commit_id = ProductionWriter(self.temp_db, role="PRIMARY").commit(bundle)
        return StageResult("PASS", {"state": "PRIMARY_SQLITE_COMMITTED" if self.production_primary else "TEMP_SQLITE_COMMITTED", "commit_id": self.context.source_commit_id, "database": str(self.temp_db), "fact_ready": self.context.fact_ready, "presence_only_rows": sum(1 for row in products if row.get("_historical_minimal"))})
    def _detail_plan(self) -> StageResult:
        from .detail_stage import plan_detail_refresh
        planned = plan_detail_refresh(self.records or [], db_path=self.temp_db, max_age_days=int((self.cfg.get("workflow_v2") or {}).get("detail_max_age_days", 7)))
        _write_json(self.directory / "detail_plan.json", planned); _write_csv(self.directory / "detail_plan.csv", planned)
        return StageResult("PASS", {"planned": len(planned), "skus": [row["sku"] for row in planned], "state_source": "product_detail_state"})
    def _detail_enrich(self) -> StageResult:
        from .detail_stage import classify_detail_outcome
        pending = [str(row.get("sku") or row.get("official_sku")) for row in self.records or [] if classify_detail_outcome(row) == "DETAIL_PENDING"]
        plan = self._load_json_artifact("detail_plan.json", [])
        adapter_result: Mapping[str, Any] = {}
        adapter = self.detail_adapter
        if adapter is None and plan and bool(((self.cfg.get("workflow_v2") or {}).get("detail_retry") or {}).get("enabled", False)):
            adapter = self._default_detail_adapter
        if plan and adapter is not None:
            adapter_result = dict(adapter(
                records=[dict(row) for row in (self.records or [])],
                plan=list(plan), business_date=self.context.business_date,
                workflow_run_id=self.context.workflow_run_id,
            ) or {})
            updated = adapter_result.get("records")
            if isinstance(updated, list):
                self.records = [dict(row) for row in updated]
                _write_json(self.directory / "records.json", self.records)
            self.context.detail_commit_id = str(adapter_result.get("detail_commit_id") or "") or self.context.detail_commit_id
            pending = [str(row.get("sku") or row.get("official_sku")) for row in self.records or [] if classify_detail_outcome(row) == "DETAIL_PENDING"]
        return StageResult("PASS", {"completed": len(self.records or []) - len(pending), "pending": pending, "adapter": "injected-existing-detail-retry-contract" if self.detail_adapter else ("existing-detail-retry-contract" if adapter else "disabled"), "adapter_result": dict(adapter_result)})

    def _default_detail_adapter(self, *, records: list[dict[str, Any]], plan: list[dict[str, Any]],
                                business_date: str, workflow_run_id: str) -> dict[str, Any]:
        """Use the established detail-retry/apply contract on the canary DB."""
        if self.production_primary:
            return {'records': records, 'pending': [str(row.get('sku') or '') for row in plan],
                    'status': 'DAILY_DETAIL_RETRY_REQUIRED'}
        parent_run_id = str(self.context.extraction_run_id or "")
        if not parent_run_id or not self.cfg.get("paths"):
            return {"records": records, "pending": [str(row.get("sku") or "") for row in plan], "status": "NOT_CONFIGURED"}
        from ..orchestrator.detail_retry import _completed_details, _snapshot_root, run_detail_retry
        retry_report = run_detail_retry(dict(self.cfg), parent_run_id)
        parent = _snapshot_root(self.cfg["paths"], parent_run_id)
        completed = _completed_details(parent)
        updated = [dict(row) for row in records]
        for row in updated:
            detail = completed.get(str(row.get("sku") or row.get("official_sku") or ""))
            if detail:
                for field in ("name_es", "cat1_es", "cat2_es", "spec_es", "desc_es", "details_es", "product_url", "image_url"):
                    if detail.get(field) not in (None, ""):
                        row[field] = detail[field]
                row["detail_status"] = "COMPLETE"
        details_by_sku = {
            str(row.get("sku") or row.get("official_sku") or ""): row
            for row in updated if str(row.get("sku") or row.get("official_sku") or "") in completed
        }
        detail_commit_id = ""
        if details_by_sku:
            from ..database.production import apply_detail_corrections
            from ..operations.batch_staging import staging_from_config
            staging = staging_from_config(self.cfg, self.temp_db) if self.production_primary else None
            applied = apply_detail_corrections(
                self.temp_db, parent_run_id=workflow_run_id,
                details_by_sku=details_by_sku, mode="APPLY", source_run_date=business_date,
                staging=staging,
            )
            detail_commit_id = str(applied.get("commit_id") or "")
        return {"records": updated, "detail_commit_id": detail_commit_id,
                "retry_report": retry_report, "completed": len(details_by_sku)}
    def _translation_source_audit(self) -> StageResult:
        if not self.context.source_ready: return StageResult("BLOCKED", {"reason": "SOURCE_NOT_READY"}, "TRANSLATION_SOURCE_NOT_READY")
        pending_fields = []
        ready_fields = []
        for row in self.records or []:
            pending = str(row.get("detail_status") or "").upper() in {"PENDING", "DETAIL_PENDING", "INCOMPLETE", "ACCESS_INTERRUPTED", "403", "429", "CHALLENGE", "TIMEOUT"}
            for field in ("name_es", "cat1_es", "cat2_es", "spec_es", "desc_es", "details_es"):
                value = str(row.get(field) or "").strip()
                if not value:
                    if pending and field in {"desc_es", "details_es"}:
                        pending_fields.append({"sku": row.get("sku"), "field": field, "status": "PENDING_DETAIL"})
                    continue
                ready_fields.append({"sku": row.get("sku"), "field": field, "status": "READY"})
        return StageResult("PASS", {"translation_source_ready": True, "source_hashes": len(self.records or []), "ready_fields": ready_fields, "pending_fields": pending_fields, "field_level": True})
    def _registry_ingest(self) -> StageResult:
        ingest_task_id = None
        exact = self.production_primary and (self.cfg.get('sqlite_backup_v1') or {}).get('exact_daily_replay') is True
        if exact:
            from .fact_adapter import load_committed_daily_source
            from ..operations.registry_approval_batch import run_configured_ingest_task
            from ..operations.storage_foundation import StorageError
            source = load_committed_daily_source(self.cfg, business_date=self.context.business_date)
            if (source['primary_head'] != self.context.source_commit_id or
                source['collection_run_id'] != self._translation_source_run_id()):
                raise StorageError('REGISTRY_INGEST_WORKFLOW_SOURCE_CHANGED')
            fields = ('name_es', 'cat1_es', 'cat2_es', 'spec_es', 'desc_es', 'details_es')
            records = []
            for row in self._records_for_registry():
                record = {'sku':str(row.get('sku') or row.get('official_sku') or ''),
                          **{field:row.get(field) for field in fields}}
                for field in ('_registry_allowed_fields', '_registry_observed_at'):
                    if field in row:
                        record[field] = row[field]
                records.append(record)
            records.sort(key=lambda item: item['sku'])
            request = {'source_ready':bool(self.context.source_ready), 'source_commit_id':source['primary_head'],
                       'fact_commit_id':source['fact_commit_id'], 'source_run_id':source['collection_run_id'],
                       'observed_at':self.context.business_date, 'records':records}
            scope = json.dumps(request, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
            task_id = 'workflow-ingest-' + hashlib.sha256(scope.encode('utf8')).hexdigest()
            outcome = run_configured_ingest_task(self.cfg, self.temp_db, task_id, request)
            if outcome['status'] == 'COMMITTED_RECEIPT_PENDING':
                raise StorageError('REGISTRY_INGEST_RECEIPT_PENDING_RETRY_SAME_TASK')
            result = outcome['ingest_result']
            ingest_task_id = task_id
        from ..localization.runtime_builder import build_translation_runtime
        configured_ai = dict((self.cfg.get("localization") or {}).get("ai") or {})
        allow_configured_provider = bool(self.auto_translation and self.provider is None and configured_ai.get("enabled"))
        self.translation_runtime = build_translation_runtime(self._runtime_cfg(), db_path=self.temp_db, allow_provider=allow_configured_provider)
        if not exact:
            result = self.translation_runtime.registry.ingest_records(self._records_for_registry(), source_run_id=self._translation_source_run_id(), observed_at=self.context.business_date)
        details = {"registry": "TranslationRegistryV1", **result,
                   "production_registry_write": self.production_primary, "formal_chinese_changes": 0}
        if ingest_task_id:
            details["ingest_task_id"] = ingest_task_id
        return StageResult("PASS", details)
    def _translation_plan(self) -> StageResult:
        if self.translation_runtime is None: self._registry_ingest()
        from ..database.connection import connect
        with connect(self.temp_db) as db:
            # A production registry is a durable queue shared by many runs.
            # Workflow V2 must consume only work created by this source run;
            # selecting every PENDING row would turn a one-SKU smoke into an
            # unbounded historical Qwen batch and claim unrelated work.
            rows = [dict(row) for row in db.execute(
                "SELECT official_sku AS sku, requested_fields, source_hash, reason "
                "FROM translation_queue WHERE run_id=? AND status IN ('PENDING','RETRY','CLAIMED') ORDER BY created_at",
                (self._translation_source_run_id(),),
            ).fetchall()]
        self.translation_plan = rows
        _write_json(self.directory / "translation_plan.json", rows); _write_csv(self.directory / "translation_plan.csv", rows)
        return StageResult("PASS", {"queued": len(rows), "registry_queue": True})

    def _translation_source_run_id(self) -> str:
        return str(self.context.collection_run_id or self.context.workflow_run_id) if self.production_primary else self.context.workflow_run_id
    def _recoverable_translation_claim(self, checkpoint_path: Path, ingest_task_id: str | None, batch_limit: int):
        from ..database.connection import connect
        from ..operations.backup_manager import _publish_json
        from ..operations.storage_foundation import StorageError

        if not ingest_task_id:
            raise StorageError("WORKFLOW_TRANSLATION_INGEST_RECEIPT_REQUIRED")
        scope = {"workflow_run_id": self.context.workflow_run_id,
                 "source_commit_id": self.context.source_commit_id,
                 "source_run_id": self._translation_source_run_id(),
                 "ingest_task_id": ingest_task_id}
        checkpoint = None
        if checkpoint_path.is_symlink():
            raise StorageError("WORKFLOW_TRANSLATION_CHECKPOINT_INVALID")
        if checkpoint_path.exists():
            checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
            if (not isinstance(checkpoint, dict) or checkpoint.get("scope") != scope or
                    type(checkpoint.get("sequence")) is not int or checkpoint["sequence"] < 1 or
                    type(checkpoint.get("limit")) is not int or checkpoint["limit"] < 1 or
                    type(checkpoint.get("finished")) is not bool):
                raise StorageError("WORKFLOW_TRANSLATION_CHECKPOINT_INVALID")
        with connect(self.temp_db) as db:
            pending = db.execute(
                "SELECT 1 FROM translation_queue WHERE run_id=? AND status IN ('PENDING','RETRY','CLAIMED') LIMIT 1",
                (scope["source_run_id"],),
            ).fetchone()
        if checkpoint is None or (checkpoint["finished"] and pending):
            checkpoint = {"scope": scope, "sequence": checkpoint["sequence"] + 1 if checkpoint else 1,
                          "limit": batch_limit, "finished": False}
            checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
            _publish_json(checkpoint_path, checkpoint)
        sequence = checkpoint["sequence"]
        claim = {"source_run_id": scope["source_run_id"], "source_commit_id": scope["source_commit_id"],
                 "ingest_task_id": ingest_task_id, "worker_id": f"workflow-v2:{scope['workflow_run_id']}:{sequence}",
                 "limit": checkpoint["limit"]}
        encoded = json.dumps(claim, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return "workflow-claim-" + hashlib.sha256(encoded).hexdigest(), claim, checkpoint

    def _qwen_translate(self) -> StageResult:
        exact = self.production_primary and (self.cfg.get("sqlite_backup_v1") or {}).get("exact_daily_replay") is True
        checkpoint_path = self.directory / "translation_claim.json"
        if not self.translation_plan and not (exact and (checkpoint_path.exists() or checkpoint_path.is_symlink())):
            return StageResult("PASS", {"called": 0, "reason": "NO_CHANGED_FIELDS"})
        if not self.auto_translation: return StageResult("SKIPPED", {"reason": "AUTO_TRANSLATION_DISABLED", "queued": len(self.translation_plan)})
        if not self.context.source_ready or not self.context.source_commit_id: return StageResult("BLOCKED", {"reason": "QWEN_GATE_NOT_SATISFIED"}, "QWEN_GATE_BLOCKED")
        ingest = self.stages.get("REGISTRY_INGEST", StageResult())
        if self.translation_runtime is None or (exact and not ingest.details.get("ingest_task_id")):
            ingest = self._registry_ingest()
        provider = self.provider or self.translation_runtime.provider
        if provider is None or not hasattr(provider, "translate"):
            return StageResult("BLOCKED", {"reason": "PROVIDER_NOT_CONFIGURED"}, "TRANSLATION_PROVIDER_MISSING")
        self.translation_runtime.resolver.provider = provider
        self.translation_runtime.worker.resolver.provider = provider
        options = dict(self.cfg.get("workflow_v2") or {})
        configured_limit = int(options.get("translation_batch_limit") or 50)
        batch_limit = max(1, configured_limit if exact else min(len(self.translation_plan), configured_limit))
        if exact:
            from ..operations.backup_manager import _publish_json
            from ..operations.candidate_batch_worker import process_claimed_provider_batch
            from ..operations.registry_approval_batch import run_configured_claim_task
            from ..operations.storage_foundation import StorageError

            claim_id, claim, checkpoint = self._recoverable_translation_claim(
                checkpoint_path, ingest.details.get("ingest_task_id"), batch_limit)
            batch_limit = claim["limit"]
            receipt = run_configured_claim_task(self.cfg, self.temp_db, claim_id, claim, allow_consumed=True)
            if receipt["status"] not in {"COMMITTED", "ALREADY_COMMITTED"}:
                raise StorageError("WORKFLOW_TRANSLATION_CLAIM_RECEIPT_PENDING")
            result = process_claimed_provider_batch(
                self.cfg, self.temp_db, claim_task_id=claim_id, claim=claim, worker=self.translation_runtime.worker)
        else:
            result = self.translation_runtime.worker.process_once(
                limit=batch_limit,
                worker_id=f"workflow-v2:{self.context.workflow_run_id}",
                run_id=self._translation_source_run_id(),
            )
        from ..database.connection import connect
        canonical_to_field = {"name": "name", "cat1": "cat1", "cat2": "cat2", "spec": "spec", "description": "description", "details": "details"}
        grouped: dict[str, dict[str, Any]] = {}
        with connect(self.temp_db) as db:
            revisions = db.execute("""SELECT DISTINCT s.official_sku,u.field_name,r.revision_id,r.target_text,
                r.source_hash,r.qa_status,r.canonical_qa_status,r.review_status
                FROM translation_revisions r JOIN translation_units u ON u.current_revision_id=r.revision_id
                JOIN translation_source_versions s ON s.source_version_id=u.source_version_id
                JOIN translation_queue q ON q.official_sku=s.official_sku AND q.source_hash=s.source_hash
                    AND q.requested_fields=CASE u.field_name
                        WHEN 'name_es' THEN 'name' WHEN 'cat1_es' THEN 'cat1'
                        WHEN 'cat2_es' THEN 'cat2' WHEN 'spec_es' THEN 'spec'
                        WHEN 'desc_es' THEN 'description' WHEN 'details_es' THEN 'details'
                    END
                WHERE q.run_id=? AND q.status='COMPLETED'""", (self._translation_source_run_id(),)).fetchall()
        for row in revisions:
            item = grouped.setdefault(str(row[0]), {"sku": str(row[0]), "status": "PASS", "fields": {}, "source_hash": str(row[4]), "qa": {"status": str(row[5]), "overall_ready": True}})
            item["fields"][canonical_to_field.get(str(row[1]), str(row[1]))] = str(row[3] or "")
        self.translation_results = list(grouped.values()) or [{"sku": "", "status": "RETRY", "fields": {}, "worker": result.as_dict()}]
        for item in self.translation_results: item.setdefault("worker", result.as_dict())
        _write_json(self.directory / "translation_result.json", self.translation_results)
        _write_csv(self.directory / "translation_result.csv", self.translation_results)
        # ``translation_plan`` is the complete run-scoped plan and is kept
        # intact across resume.  Remaining work must come from the durable
        # queue, otherwise the second batch is reported as if the first batch
        # had never completed.
        with connect(self.temp_db) as db:
            queue_counts = dict(db.execute(
                "SELECT status,COUNT(*) FROM translation_queue WHERE run_id=? GROUP BY status",
                (self._translation_source_run_id(),),
            ))
        remaining = sum(queue_counts.get(status, 0) for status in ("PENDING", "RETRY", "CLAIMED"))
        failures = queue_counts.get("FAILED", 0) if exact else result.failed
        provider_calls = result.provider_calls if exact else result.completed + result.retried + result.failed + result.blocked
        details = {"called": provider_calls, "provider_calls": provider_calls, "batch_limit": batch_limit, "queued": len(self.translation_plan), "remaining": remaining, "worker": result.as_dict()}
        if exact:
            details["run_queue"] = queue_counts
            _publish_json(checkpoint_path, {**checkpoint, "finished": True})
        if remaining:
            status = "DEGRADED" if result.retried else ("PENDING" if failures == 0 else "DEGRADED")
            details["reason"] = "TRANSLATION_PROVIDER_RETRY" if result.retried else "TRANSLATION_BATCH_REMAINS"
        elif failures:
            status = "FAILED"
        else:
            # A blocked unit is surfaced by Translation QA as a deterministic
            # translation blocker; it must not prevent the QA stage from
            # producing the field-level evidence.
            status = "PASS"
        return StageResult(status, details, "TRANSLATION_PROVIDER_FAILED" if failures else None, retryable=bool(remaining or result.retried))
    def _translation_qa(self) -> StageResult:
        if not self.translation_results:
            self.context.translation_ready = not self.translation_plan
            return StageResult("SKIPPED", {"reason": "NO_TRANSLATION_RESULTS"})
        rows = [{"sku": row.get("sku"), "qa_status": (row.get("qa") or {}).get("status", row.get("status")), "status": row.get("status")} for row in self.translation_results]; _write_csv(self.directory / "translation_qa.csv", rows)
        worker = self.stages.get("QWEN_TRANSLATE", StageResult()).details.get("worker", {})
        if self.stages.get("QWEN_TRANSLATE", StageResult()).status in {"PENDING", "DEGRADED"}:
            self.context.translation_ready = False; self.context.translation_pending = True
            return StageResult("PENDING", {"reason": "TRANSLATION_BATCH_REMAINS", "rows": rows, "remaining": self.stages.get("QWEN_TRANSLATE").details.get("remaining", 0)}, retryable=True)
        run_queue = self.stages.get("QWEN_TRANSLATE", StageResult()).details.get("run_queue", {})
        passed = all(row.get("status") == "PASS" for row in self.translation_results) and not (
            int(worker.get("blocked", 0) or 0) or run_queue.get("BLOCKED", 0))
        self.context.translation_ready = passed
        if not passed:
            return StageResult("BLOCKED", {"passed": False, "rows": rows, "worker": worker}, "TRANSLATION_QA_FAILED")
        return StageResult("PASS", {"passed": True, "rows": rows})
    def _translation_policy(self) -> StageResult:
        if not self.translation_results: self.context.translation_ready = not self.translation_plan; return StageResult("SKIPPED", {"reason": "NO_RESULTS"})
        if self.stages.get("TRANSLATION_QA", StageResult()).status in {"PENDING", "DEGRADED"}:
            self.context.translation_ready = False; self.context.translation_pending = True
            return StageResult("PENDING", {"reason": "TRANSLATION_QA_PENDING"}, retryable=True)
        if self.translation_runtime is None:
            self._registry_ingest()
        from ..database.connection import connect
        from ..knowledge.approval import LOW_RISK_FIELDS
        field_map = {"name_es": "name", "cat1_es": "cat1", "cat2_es": "cat2", "spec_es": "spec", "desc_es": "description", "details_es": "details"}
        decisions = []
        with connect(self.temp_db) as db:
            rows = db.execute("""SELECT DISTINCT s.official_sku,u.field_name,u.unit_id,r.revision_id,r.source_hash,
                r.qa_status,r.canonical_qa_status,r.review_status,r.target_text,r.target_hash
                FROM translation_revisions r JOIN translation_units u ON u.current_revision_id=r.revision_id
                JOIN translation_source_versions s ON s.source_version_id=u.source_version_id
                JOIN translation_queue q ON q.official_sku=s.official_sku AND q.source_hash=s.source_hash
                    AND q.requested_fields=CASE u.field_name
                        WHEN 'name_es' THEN 'name' WHEN 'cat1_es' THEN 'cat1'
                        WHEN 'cat2_es' THEN 'cat2' WHEN 'spec_es' THEN 'spec'
                        WHEN 'desc_es' THEN 'description' WHEN 'details_es' THEN 'details'
                    END
                WHERE q.run_id=? AND q.status='COMPLETED' ORDER BY r.revision_id""", (self._translation_source_run_id(),)).fetchall()
        exact_policy = self.production_primary and (self.cfg.get('sqlite_backup_v1') or {}).get('exact_daily_replay') is True
        if exact_policy and self.allow_high_risk_auto_approval:
            raise ValueError('REGISTRY_POLICY_HIGH_RISK_AUTO_FORBIDDEN')
        for row in rows:
            ready = bool(self.context.source_ready and self.context.source_commit_id
                         and str(row[5] or "").upper() == "PASS"
                         and str(row[6] or "NOT_RUN").upper() in {"PASS", "NOT_REQUIRED"})
            canonical_field = field_map.get(str(row[1]), str(row[1]))
            auto_allowed = canonical_field in LOW_RISK_FIELDS or self.allow_high_risk_auto_approval
            human_approved = ready and str(row[7] or "").upper() in {"APPROVED", "HUMAN_APPROVED", "HUMAN_REVIEWED", "LOCKED"}
            decision = (
                "HUMAN_APPROVED" if human_approved else
                "AUTO_VALIDATED" if ready and self.auto_policy and auto_allowed else
                "REVIEW_REQUIRED"
            )
            decisions.append({"decision_id": f"{row[3]}:QWEN_AUTO_VALIDATE_V1", "revision_id": row[3], "unit_id": row[2], "sku": row[0], "field": row[1], "fields": [row[1]], "decision": decision, "policy_id": "QWEN_AUTO_VALIDATE_V1", "policy_version": "QWEN_AUTO_VALIDATE_V1", "source_hash": row[4], "qa_status": row[5], "canonical_qa_status": row[6], "rules_passed": ["SOURCE_READY", "FACT_COMMITTED", "TYPED_QA_PASS", "CANONICAL_QA_PASS" if str(row[6]).upper() == "PASS" else "CANONICAL_QA_NOT_REQUIRED"], "rules_failed": [] if ready else ["AUTO_POLICY_GATE"]})
            if exact_policy:
                decisions[-1]['target_hash'] = row[9]
            if human_approved:
                decisions[-1]["rules_passed"].append("HUMAN_APPROVAL_PRESENT")
            if not exact_policy:
                self.translation_runtime.registry.record_policy_decision(str(row[3]), decision=decision, policy_id="QWEN_AUTO_VALIDATE_V1", policy_version="QWEN_AUTO_VALIDATE_V1", evidence={"sku": row[0], "field": row[1], "source_hash": row[4], "qa_status": row[5], "canonical_qa_status": row[6], "review_status": row[7], "decision_id": f"{row[3]}:QWEN_AUTO_VALIDATE_V1"})
                if decision == "AUTO_VALIDATED":
                    self.translation_runtime.registry.approve_revision(str(row[3]), actor="human:workflow-v2-auto-policy")
        if exact_policy and decisions:
            from ..operations.registry_approval_batch import run_configured_policy_task
            from ..operations.storage_foundation import StorageError
            context = {'source_ready': bool(self.context.source_ready), 'auto_policy': bool(self.auto_policy),
                       'source_commit_id': self.context.source_commit_id, 'queue_run_id': self._translation_source_run_id()}
            scope = {'workflow_run_id': self.context.workflow_run_id, 'queue_run_id': context['queue_run_id'],
                     'revisions': [(item['revision_id'], item['target_hash']) for item in decisions]}
            task_id = 'workflow-policy-' + hashlib.sha256(json.dumps(scope, sort_keys=True,
                ensure_ascii=False, separators=(',', ':')).encode('utf8')).hexdigest()
            result = run_configured_policy_task(self.cfg, self.temp_db,
                task_id, decisions, context=context)
            if result['status'] == 'COMMITTED_RECEIPT_PENDING':
                raise StorageError('REGISTRY_POLICY_RECEIPT_PENDING_RETRY_SAME_TASK')
            if result['status'] == 'ALREADY_COMMITTED':
                decisions = result['policy_decisions']
        self.policy_results = decisions
        _write_json(self.directory / "translation_policy.json", self.policy_results); _write_csv(self.directory / "translation_policy.csv", self.policy_results)
        self.context.translation_ready = all(row["decision"] in {"AUTO_VALIDATED", "HUMAN_APPROVED"} for row in self.policy_results)
        review = any(row["decision"] == "REVIEW_REQUIRED" for row in self.policy_results)
        self.context.review_required = review
        if self.context.translation_ready:
            return StageResult("PASS", {"decisions": self.policy_results})
        if review and not self.auto_policy:
            return StageResult("REVIEW_REQUIRED", {"reason": "HUMAN_APPROVAL_REQUIRED", "translation_ready": False, "review_required": True, "decisions": self.policy_results})
        return StageResult("BLOCKED", {"decisions": self.policy_results}, "AUTO_POLICY_BLOCKED")
    def _translation_apply(self) -> StageResult:
        policy_status = self.stages.get("TRANSLATION_POLICY", StageResult()).status
        if not self.apply_enabled and policy_status in {"PENDING", "REVIEW_REQUIRED"}:
            self.context.apply_pending = True
            return StageResult("PENDING", {"reason": "AWAITING_TRANSLATION_APPROVAL", "production_mutation": False})
        if not self.apply_enabled: return StageResult("NOT_REQUIRED", {"reason": "TRANSLATION_APPLY_DISABLED", "production_mutation": False})
        if not self.context.translation_ready: return StageResult("PENDING", {"reason": "AWAITING_TRANSLATION_APPROVAL", "production_mutation": False})
        if self.translation_runtime is None:
            self._registry_ingest()
        from ..knowledge.storage import KnowledgeStore
        store = KnowledgeStore(self.temp_db, role="PRIMARY")
        staged = store.stage_approved_registry_patches(
            expected_base_commit_id=self.context.source_commit_id,
            actor="human:workflow-v2-local-canary",
            queue_run_id=self._translation_source_run_id(),
        )
        from ..database.production import apply_approved_localization_patches
        from ..operations.batch_staging import staging_from_config
        staging = staging_from_config(self.cfg, self.temp_db) if self.production_primary else None
        applied = apply_approved_localization_patches(
            self.temp_db, patch_ids=staged["patch_ids"], expected_base_commit_id=self.context.source_commit_id,
            actor="service:workflow-v2-local-canary", run_id=f"{self.context.workflow_run_id}-localization-apply",
            staging=staging,
        ) if staged["patch_ids"] else {"applied_fields": 0}
        # The apply coordinator creates a real immutable commit batch.  Keep
        # that exact ID in the workflow context so export provenance and
        # resume/report consumers never have to infer or reconstruct it.
        self.context.localization_commit_id = str(
            applied.get("commit_id") or self.context.source_commit_id or ""
        ) or None
        return StageResult("PASS", {"changed_fields": applied.get("applied_fields", 0), "commit_id": self.context.localization_commit_id, "patches": staged.get("patch_ids", [])})
    def _export_audit(self) -> StageResult:
        apply_stage = self.stages.get("TRANSLATION_APPLY", StageResult())
        if apply_stage.status not in {"PASS", "NOT_REQUIRED"}:
            # Phase 3 consumes the PRIMARY Chinese projection created by
            # Localization Apply.  A review-required Phase 2 is continuable
            # for the workflow state machine, but it is not permission to
            # construct an audited export from partially applied rows.
            self.context.export_ready = False
            self.context.export_pending = True
            return StageResult(
                "PENDING",
                {
                    "reason": "LOCALIZATION_APPLY_PENDING",
                    "translation_apply_status": apply_stage.status,
                    "production_mutation": False,
                },
                retryable=True,
            )
        es = [dict(row) for row in self.records or []]
        zh = [dict(row) for row in self.records or []]
        if self.translation_runtime is not None:
            from ..database.connection import connect
            with connect(self.temp_db) as db:
                localized = {str(row[0]): dict(row) for row in db.execute("SELECT official_sku,name,cat1,cat2,spec,description,details,review_status,source_hash,freshness_status FROM product_localizations WHERE language='zh'").fetchall()}
                revision_rows = db.execute(
                    """SELECT s.official_sku,u.field_name,r.source_hash,r.review_status,
                              r.qa_status,r.canonical_qa_status
                       FROM translation_revisions r
                       JOIN translation_units u ON u.current_revision_id=r.revision_id
                       JOIN translation_source_versions s ON s.source_version_id=u.source_version_id
                      WHERE s.source_run_id=?""",
                    (self._translation_source_run_id(),),
                ).fetchall()
            approved_fields: dict[str, set[str]] = {}
            approved_hash: dict[str, str] = {}
            registry_field_names = {"name_es": "name", "cat1_es": "cat1", "cat2_es": "cat2", "spec_es": "spec", "desc_es": "description", "details_es": "details"}
            for item in revision_rows:
                if (str(item[3] or "").upper() in {"APPROVED", "HUMAN_REVIEWED", "LOCKED"}
                        and str(item[4] or "").upper() == "PASS"
                        and str(item[5] or "NOT_RUN").upper() in {"PASS", "NOT_REQUIRED"}):
                    approved_fields.setdefault(str(item[0]), set()).add(registry_field_names.get(str(item[1]), str(item[1])))
                    approved_hash[str(item[0])] = str(item[2] or "")
            for row in zh:
                sku = str(row.get("sku") or "")
                loc = localized.get(sku, {})
                row.update({"name_zh": loc.get("name") or row.get("name_zh", ""), "cat1_zh": loc.get("cat1") or row.get("cat1_zh", ""), "cat2_zh": loc.get("cat2") or row.get("cat2_zh", ""), "spec_zh": loc.get("spec") or row.get("spec_zh", ""), "desc_zh": loc.get("description") or row.get("desc_zh", ""), "details_zh": loc.get("details") or row.get("details_zh", "")})
                if loc:
                    canonical_by_source = {"name_es": "name", "cat1_es": "cat1", "cat2_es": "cat2", "spec_es": "spec", "desc_es": "description", "details_es": "details"}
                    required_fields = {canonical_by_source[field] for field in canonical_by_source if str(row.get(field) or "").strip()}
                    row["translation_status"] = "APPROVED" if required_fields.issubset(approved_fields.get(sku, set())) else (loc.get("review_status") or "")
                    row["translation_source_hash"] = approved_hash.get(sku) or loc.get("source_hash") or ""
                    row["translation_freshness"] = loc.get("freshness_status") or ""
                    # Older catalog rows predate the Registry approval model.
                    # If their current source hash, aggregate freshness and
                    # required field values are all valid, audit the actual
                    # field content instead of treating a legacy row label
                    # (PENDING/FALLBACK_ES) as a missing translation.
                    current_source_hash = str(row.get("source_hash") or "")
                    localized_source_hash = str(loc.get("source_hash") or "")
                    required_values_present = all(
                        str(row.get({"name": "name_zh", "cat1": "cat1_zh", "cat2": "cat2_zh",
                                     "spec": "spec_zh", "description": "desc_zh", "details": "details_zh"}[field]) or "").strip()
                        for field in required_fields
                    )
                    if (not required_fields.issubset(approved_fields.get(sku, set()))
                            and required_values_present
                            and current_source_hash
                            and localized_source_hash == current_source_hash
                            and str(loc.get("freshness_status") or "").upper() == "CURRENT"):
                        row["translation_status"] = "LEGACY_CURRENT"
                        row["translation_source_hash"] = localized_source_hash
                        row["translation_freshness"] = "CURRENT"
        # The two projections are separate objects even when a fixture has no
        # localization rows yet; parity is evaluated across their identities.
        from ..exporting.service import (
            ExportSource, build_es_rows, build_final_zh_projection,
            validate_output_rows,
        )
        self.es_projection = build_es_rows(es)
        final_zh = build_final_zh_projection(
            self._runtime_cfg(),
            ExportSource(
                export_date=self.context.business_date,
                run_id=self._export_source_run_id(),
                kind="SQLITE_CURRENT",
                records=tuple(zh),
                source_master_file_hash=None,
                source_commit_id=self.context.localization_commit_id or self.context.source_commit_id,
            ),
        )
        self.zh_projection = [dict(row) for row in final_zh.rows]
        self.final_zh_rows_hash = final_zh.rows_hash
        self.final_zh_repair_audit = dict(final_zh.repair_audit)
        validate_output_rows(self.es_projection)
        validate_output_rows(self.zh_projection)
        # Audit the rows that will actually be published.  The row builders
        # use frozen Chinese headers, while the audit contract uses canonical
        # field names, so join each projection back to its source metadata
        # before running the field and parity gates.
        projection_by_sku = lambda rows: {
            str(row.get("编号") or ""): dict(row) for row in rows
        }
        es_projected = projection_by_sku(self.es_projection)
        zh_projected = projection_by_sku(self.zh_projection)
        es_audit_rows: list[dict[str, Any]] = []
        zh_audit_rows: list[dict[str, Any]] = []
        zh_source_by_sku = {
            str(row.get("sku") or row.get("official_sku") or ""): dict(row)
            for row in zh
        }
        for source in es:
            sku = str(source.get("sku") or source.get("official_sku") or "")
            es_row = dict(source)
            projected = es_projected.get(sku, {})
            es_row.update({
                "name_es": projected.get("标题"), "cat1_es": projected.get("分类1"),
                "cat2_es": projected.get("分类2"), "spec_es": projected.get("规格"),
                "unit_price": projected.get("单价"), "desc_es": projected.get("描述"),
                "details_es": projected.get("产品详情"),
            })
            es_audit_rows.append(es_row)
            zh_row = dict(zh_source_by_sku.get(sku, source))
            projected = zh_projected.get(sku, {})
            zh_row.update({
                "name_zh": projected.get("标题"), "cat1_zh": projected.get("分类1"),
                "cat2_zh": projected.get("分类2"), "spec_zh": projected.get("规格"),
                "unit_price_zh": projected.get("单价"), "desc_zh": projected.get("描述"),
                "details_zh": projected.get("产品详情"),
            })
            zh_audit_rows.append(zh_row)
        es_audit = audit_es(es_audit_rows)
        # The finalized projection already ran the canonical field-fact audit
        # above. Keep this pass for readiness, freshness and malformed-output
        # checks, but never re-audit a different pre-repair representation.
        zh_audit = audit_zh(zh_audit_rows, include_field_fact_audit=False)
        if not bool(final_zh.repair_audit.get("release_ready")):
            zh_audit = {
                **zh_audit,
                "status": "FAIL",
                "issues": list(zh_audit.get("issues") or []) + [{
                    "code": "EXPORT_REPAIR_GATE_FAILED",
                    "p0_findings": final_zh.repair_audit.get("p0_findings", 0),
                    "unresolved_blocking": final_zh.repair_audit.get("unresolved_blocking_count", 0),
                }],
            }
        parity = audit_parity(es_audit_rows, zh_audit_rows)
        ready = export_readiness(source_ready=self.context.source_ready, fact_committed=bool(self.context.source_commit_id), translation_ready=self.context.translation_ready, es_audit=es_audit, zh_audit=zh_audit, parity=parity)
        self.context.export_ready = bool(ready["export_ready"])
        pending_translation = (not self.context.translation_ready and
                               self.stages.get("TRANSLATION_POLICY", StageResult()).status in {"PENDING", "REVIEW_REQUIRED"})
        self.context.export_pending = pending_translation or not self.auto_export
        self.report.update({"ES audit": es_audit, "ZH audit": zh_audit, "Parity audit": parity,
                            "Export repair audit": self.final_zh_repair_audit,
                            "audited_zh_rows_hash": self.final_zh_rows_hash})
        _write_json(self.directory / "export_readiness.json", ready); _write_csv(self.directory / "export_es_audit.csv", [{"status": es_audit["status"], "missing": json.dumps(es_audit.get("missing_required"), ensure_ascii=False)}]); _write_csv(self.directory / "export_zh_audit.csv", [{"status": zh_audit["status"], "issues": json.dumps(zh_audit.get("issues"), ensure_ascii=False)}]); _write_csv(self.directory / "export_parity_audit.csv", [{"status": parity["status"], "issues": json.dumps(parity.get("issues"), ensure_ascii=False)}])
        if self.context.export_ready:
            return StageResult("PASS", ready)
        if pending_translation:
            return StageResult("PENDING", {**ready, "reason": "TRANSLATION_PENDING"}, retryable=True)
        return StageResult("BLOCKED", ready, "EXPORT_NOT_READY")
    def _export_write(self) -> StageResult:
        if not self.context.export_ready:
            if self.context.export_pending:
                return StageResult("PENDING", {"reason": "EXPORT_GATE_PENDING", "production_mutation": False}, retryable=True)
            return StageResult("BLOCKED", {"reason": "EXPORT_GATE_BLOCKED"}, "EXPORT_GATE_BLOCKED")
        if not self.auto_export:
            self.context.export_pending = True
            return StageResult("PENDING", {"reason": "OPERATOR_PUBLICATION_REQUIRED", "production_mutation": False}, retryable=True)
        staging = self.directory / "staging"; staging.mkdir(exist_ok=True)
        pending = staging / ".pending"
        if pending.exists():
            shutil.rmtree(pending)
        pending.mkdir()
        published = False
        formal_exports: dict[str, Any] = {}
        compatibility_sync: dict[str, Any] | None = None
        try:
            _write_json(pending / "es.json", self.es_projection)
            _write_json(pending / "zh.json", self.zh_projection)
            # When the caller supplies the normal project configuration, run
            # the existing formal exporter against the isolated canary DB and
            # redirect its output into the pending directory.  Fixture tests
            # without export configuration retain the row-builder contract.
            if self.cfg.get("paths"):
                from ..exporting.service import ExportValidationError, export_catalog
                formal_root = pending / "formal"
                formal_cfg = self._runtime_cfg()
                formal_cfg["paths"] = {**dict(self.cfg.get("paths") or {}), "exports": str(formal_root)}
                export_run_id = self._export_source_run_id()
                for language in ("es", "zh"):
                    # ``PRODUCTION_RELEASE`` is a Chinese publication
                    # contract.  Spanish keeps its established export and
                    # audit path.  Only the actual Phase 3 formal-publication
                    # path may opt Chinese output into the extra release gate;
                    # canaries and operator-pending runs remain previews.
                    release_mode = (
                        "PRODUCTION_RELEASE"
                        if language == "zh" and self._is_formal_production_publication()
                        else "PREVIEW"
                    )
                    try:
                        formal_exports[language] = export_catalog(
                            formal_cfg, language=language, export_date=self.context.business_date,
                            no_images=True, run_id=export_run_id,
                            release_mode=release_mode,
                        )
                    except ExportValidationError as exc:
                        # A local canary may intentionally have no legacy
                        # operations run for the synthetic workflow id.  The
                        # V2 row-builder artifact is still valid and should
                        # not turn a committed fact/translation run into a
                        # failure.  Formal production publication remains
                        # fail-closed and re-raises this condition below.
                        if self.production_apply or "FORMAL_RUN_NOT_FOUND" not in str(exc):
                            raise
                        formal_exports[language] = {
                            "status": "SKIPPED",
                            "reason": "FORMAL_RUN_NOT_FOUND",
                            "run_id": export_run_id,
                        }
                self._assert_formal_zh_publication_contract(formal_exports)
            if self.production_apply:
                # The database commit and its compatibility projections must
                # advance together.  The localization apply creates a new
                # immutable head, so sync against that exact head rather than
                # the earlier fact commit.
                from ..database.integration import regenerate_compatibility_exports
                head = self.context.localization_commit_id or self.context.source_commit_id
                if not head:
                    return StageResult("BLOCKED", {"reason": "PRODUCTION_EXPORT_HEAD_MISSING"}, "PRODUCTION_EXPORT_HEAD_MISSING", retryable=True)
                try:
                    compatibility_sync = regenerate_compatibility_exports(self.cfg, commit_id=head)
                except Exception as exc:
                    return StageResult("BLOCKED", {"reason": "PRODUCTION_COMPATIBILITY_EXPORT_FAILED", "error": str(exc), "commit_id": head}, "PRODUCTION_COMPATIBILITY_EXPORT_FAILED", retryable=True)
                if formal_exports:
                    self._publish_formal_exports(formal_exports)
            os.replace(pending / "es.json", staging / "es.json")
            os.replace(pending / "zh.json", staging / "zh.json")
            if (pending / "formal").exists():
                if (staging / "formal").exists():
                    shutil.rmtree(staging / "formal")
                os.replace(pending / "formal", staging / "formal")
            _write_json(pending / "publish_manifest.json", {"status": "PUBLISHED", "files": ["es.json", "zh.json"], "formal_exports": formal_exports, "compatibility_sync": compatibility_sync})
            os.replace(pending / "publish_manifest.json", staging / "publish_manifest.json")
            published = True
        finally:
            if pending.exists():
                shutil.rmtree(pending)
            if not published:
                for path in (staging / "es.json", staging / "zh.json", staging / "publish_manifest.json"):
                    if path.exists():
                        path.unlink()
                if (staging / "formal").exists():
                    shutil.rmtree(staging / "formal")
        return StageResult("PASS", {"staging": str(staging), "atomic": published, "existing_exporter": True, "formal_exports": formal_exports, "compatibility_sync": compatibility_sync, "es_rows": len(self.es_projection), "zh_rows": len(self.zh_projection)})

    def _is_formal_production_publication(self) -> bool:
        """Whether this invocation will copy a validated bundle to the formal root."""
        return bool(
            self.production_apply
            and self.auto_export
            and (self.cfg.get("paths") or {}).get("exports")
        )

    def _assert_formal_zh_publication_contract(self, formal_exports: Mapping[str, Any]) -> None:
        """Fail closed before a Phase 3 bundle can reach the formal root.

        The exporter owns workbook readback and manifest construction.  The
        workflow owns the final publication boundary, so it repeats the
        release-mode and audited/published-row identity checks here instead of
        trusting a preview-shaped result at the last copy step.
        """
        if not self._is_formal_production_publication():
            return
        zh_export = formal_exports.get("zh") or {}
        if str(zh_export.get("release_mode") or "").casefold() != "production_release":
            raise ValueError("PRODUCTION_ZH_RELEASE_MODE_REQUIRED")
        audited_hash = zh_export.get("audited_zh_rows_hash")
        published_hash = zh_export.get("published_zh_rows_hash")
        if not audited_hash or not published_hash:
            raise ValueError("WORKFLOW_FINAL_ZH_ROWS_HASH_MISSING")
        if audited_hash != published_hash:
            raise ValueError("PUBLISHED_ROWS_DIFFER_FROM_AUDITED_ROWS")
        if self.final_zh_rows_hash and audited_hash != self.final_zh_rows_hash:
            raise ValueError("WORKFLOW_FINAL_ZH_ROWS_HASH_MISMATCH")
        if not zh_export.get("repair_report"):
            raise ValueError("PRODUCTION_EXPORT_REPAIR_REPORT_MISSING")

    def _publish_formal_exports(self, formal_exports: Mapping[str, Any]) -> None:
        """Publish both formal language files as one recoverable pair.

        ``export_catalog`` validates each language independently in its own
        staging root.  Production V2 adds the bilingual pair boundary here:
        copy each validated file into a same-directory temporary path, replace
        both targets, and restore the previous bytes if the second replacement
        fails.
        """
        # Guard both the orchestration call and this final side-effect method.
        # A future caller cannot bypass the release-mode check by invoking the
        # publisher directly.
        self._assert_formal_zh_publication_contract(formal_exports)
        raw_export_root = (self.cfg.get("paths") or {}).get("exports")
        if not raw_export_root:
            raise ValueError("PRODUCTION_EXPORT_PATH_MISSING")
        export_root = Path(raw_export_root)
        export_root.mkdir(parents=True, exist_ok=True)
        replacements: list[tuple[Path, Path]] = []
        for result in formal_exports.values():
            source = Path(str(result.get("output") or ""))
            manifest = Path(str(result.get("manifest") or ""))
            if not source.exists() or not manifest.exists():
                raise ValueError("PRODUCTION_EXPORT_ARTIFACT_MISSING")
            replacements.extend(((source, export_root / source.name), (manifest, export_root / manifest.name)))
            repair_report = result.get("repair_report")
            if repair_report:
                repair = Path(str(repair_report))
                if not repair.exists():
                    raise ValueError("PRODUCTION_EXPORT_REPAIR_REPORT_MISSING")
                replacements.append((repair, export_root / repair.name))
        previous = {target: (target.read_bytes() if target.exists() else None) for _, target in replacements}
        temporary: list[Path] = []
        try:
            for source, target in replacements:
                tmp = target.with_name(f".{target.name}.{self.context.workflow_run_id}.publish")
                shutil.copyfile(source, tmp)
                temporary.append(tmp)
            for tmp, (_, target) in zip(temporary, replacements):
                os.replace(tmp, target)
        except Exception:
            for tmp in temporary:
                tmp.unlink(missing_ok=True)
            for target, payload in previous.items():
                if payload is None:
                    target.unlink(missing_ok=True)
                else:
                    restore = target.with_name(f".{target.name}.{self.context.workflow_run_id}.restore")
                    restore.write_bytes(payload)
                    os.replace(restore, target)
            raise
    def _final_state(self) -> str:
        blockers = [item for item in self.stages.values() if item.status in {"BLOCKED", "FAILED", "BLOCKED_BY_DEPENDENCY"}]
        if any(item.status == "FAILED" for item in blockers): return "FAILED"
        if blockers: return "BLOCKED"
        if any(item.status == "DEGRADED" for item in self.stages.values()): return "DEGRADED"
        if any(item.status in {"PENDING", "REVIEW_REQUIRED"} for item in self.stages.values()): return "SUCCESS_WITH_PENDING"
        if not self.context.export_ready and self.context.export_pending: return "SUCCESS_WITH_PENDING"
        return "SUCCESS"


def run_workflow_v2(cfg: Mapping[str, Any], *, business_date: str | None = None, run_id: str | None = None,
                    resume: bool = False, records: list[dict[str, Any]] | None = None, provider: Any = None,
                    expected_skus: Iterable[str] | None = None, expected_new_skus: Iterable[str] | None = None,
                    expected_reappeared_skus: Iterable[str] | None = None, dry_run: bool = True,
                    auto_translation: bool | None = None, auto_policy: bool | None = None, auto_export: bool | None = None,
                    apply_enabled: bool = False, production_apply: bool = False, production_mode: bool = False,
                    temp_db: Path | None = None, detail_adapter: Any = None,
                    extraction_adapter: Any = None,
                    allow_high_risk_auto_approval: bool = False) -> dict[str, Any]:
    root = Path(cfg.get("project_root") or ".") / "runtime" / "reports" / "workflow_v2"
    options = dict(cfg.get("workflow_v2") or {})
    from ..config import config_evidence, validate_phase1_profile
    evidence = config_evidence(dict(cfg))
    if production_mode:
        if not evidence.get("profile_path"):
            raise ValueError("PRODUCTION_TRANSLATION_PROFILE_REQUIRED")
        invalid = validate_phase1_profile(dict(cfg))
        if invalid:
            raise ValueError("PRODUCTION_TRANSLATION_PROFILE_INVALID:" + ",".join(invalid))
    if resume and (not run_id or not business_date):
        candidates = sorted(root.glob(f"*/{run_id or '*'}")) if root.exists() else []
        candidates = [path for path in candidates if (path / "workflow_state.json").exists()]
        if not candidates:
            raise ValueError("WORKFLOW_RUN_NOT_FOUND")
        if len(candidates) > 1:
            raise ValueError("WORKFLOW_RUN_AMBIGUOUS")
        run_id = candidates[0].name
        if not business_date:
            business_date = candidates[0].parent.name
    context = new_context(root, business_date=business_date, run_id=run_id)
    context.config_evidence = evidence
    context.production_mode = "translation" if production_mode else ("apply" if production_apply else None)
    context.production_apply = bool(production_apply)
    context.parent_workflow_run_id = context.workflow_run_id
    from ..database.integration import database_path, storage_mode
    configured_primary = Path(database_path(cfg)).resolve()
    if production_apply or production_mode:
        # Production mode is intentionally multi-gated.  It must target the
        # configured PRIMARY database and cannot be combined with the canary
        # temp-db path.  The old behavior silently created a workflow-local
        # SQLite file, which looked like a successful production commit while
        # leaving PRIMARY unchanged.
        if dry_run:
            raise ValueError("WORKFLOW_V2_PRODUCTION_REQUIRES_NO_DRY_RUN")
        if not options.get("enabled", False):
            raise ValueError("WORKFLOW_V2_PRODUCTION_NOT_ENABLED")
        if storage_mode(cfg) != "SQLITE_PRIMARY":
            raise ValueError("WORKFLOW_V2_PRODUCTION_REQUIRES_SQLITE_PRIMARY")
        knowledge = dict(cfg.get("knowledge") or {})
        localization = dict(cfg.get("localization") or {})
        if production_apply and (not bool(knowledge.get("production_apply_enabled")) or not bool(localization.get("production_apply_enabled"))):
            raise ValueError("WORKFLOW_V2_PRODUCTION_APPLY_DISABLED")
        if temp_db is not None and Path(temp_db).resolve() != configured_primary:
            raise ValueError("WORKFLOW_V2_PRODUCTION_DB_MUST_BE_CONFIGURED_PRIMARY")
        temp_db = configured_primary
    elif temp_db is not None and Path(temp_db).resolve() == configured_primary:
        raise ValueError("WORKFLOW_V2_PRODUCTION_DB_FORBIDDEN")
    runner = WorkflowV2Runner(root=root, context=context, records=records, expected_skus=expected_skus, expected_new_skus=expected_new_skus, expected_reappeared_skus=expected_reappeared_skus, provider=provider, auto_translation=options.get("auto_translation", {}).get("enabled", False) if auto_translation is None else auto_translation, auto_policy=options.get("auto_policy_approval", {}).get("enabled", False) if auto_policy is None else auto_policy, auto_export=options.get("auto_export", {}).get("enabled", False) if auto_export is None else auto_export, apply_enabled=apply_enabled, dry_run=dry_run, production_apply=production_apply, production_mode=production_mode, temp_db=temp_db, cfg=cfg, detail_adapter=detail_adapter, extraction_adapter=extraction_adapter, allow_high_risk_auto_approval=allow_high_risk_auto_approval)
    return runner.run(resume=resume).as_dict()
