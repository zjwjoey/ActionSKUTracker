"""Field-level translation queue consumer.

The daily collector only registers immutable source versions and enqueues
unresolved fields.  This worker is the explicit bridge from that queue to the
single resolver: it claims atomically, resolves one field, records an
append-only registry revision, and then completes (or retries) the queue row.
It never writes ``product_localizations`` or any other PRIMARY projection.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

from ..operations.storage_foundation import StorageError
from .contracts import SourceFacts, source_hash
from .qa import guard_translation
from .repair import repair_field
from .resolver import TranslationResolver
from .registry.repository import LocalizationRegistry
from .providers.base import ProviderError
from .protection.tokens import ProtectedTokenError
from .canonical_qa import canonical_guard
from .product_family import context_for_field


_SOURCE_TO_CANONICAL = {
    "name_es": "name", "cat1_es": "cat1", "cat2_es": "cat2",
    "spec_es": "spec", "desc_es": "description", "details_es": "details",
}


@dataclass(frozen=True)
class QueueWorkerResult:
    claimed: int
    completed: int
    retried: int
    failed: int
    blocked: int
    review_required: int = 0
    provider_calls: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "claimed": self.claimed,
            "completed": self.completed,
            "retried": self.retried,
            "failed": self.failed,
            "blocked": self.blocked,
            "review_required": self.review_required,
            "production_writes": 0,
        }


class TranslationQueueWorker:
    def __init__(self, registry: LocalizationRegistry, resolver: TranslationResolver) -> None:
        self.registry = registry
        self.resolver = resolver

    def _source_record(self, item: Mapping[str, Any]) -> dict[str, Any]:
        from ..database.connection import connect

        with connect(self.registry.path) as db:
            row = db.execute(
                """SELECT source_fields_json FROM translation_source_versions
                   WHERE official_sku=? AND source_hash=? ORDER BY created_at DESC LIMIT 1""",
                (str(item["official_sku"]), str(item["source_hash"])),
            ).fetchone()
        if not row:
            raise ValueError("QUEUE_SOURCE_VERSION_MISSING")
        try:
            fields = json.loads(row[0] or "{}")
        except json.JSONDecodeError as exc:
            raise ValueError("QUEUE_SOURCE_FIELDS_INVALID") from exc
        if not isinstance(fields, dict):
            raise ValueError("QUEUE_SOURCE_FIELDS_INVALID")
        record: dict[str, Any] = {"sku": str(item["official_sku"])}
        record.update(fields)
        if source_hash(record) != str(item["source_hash"]):
            raise ValueError("QUEUE_SOURCE_HASH_MISMATCH")
        return record

    @staticmethod
    def _requested_field(value: Any) -> str:
        raw = str(value or "").strip()
        if raw.startswith("["):
            try:
                values = json.loads(raw)
                raw = str(values[0] if isinstance(values, list) and values else "")
            except json.JSONDecodeError:
                pass
        return _SOURCE_TO_CANONICAL.get(raw, raw)

    def _record_provider_failure(self, exc: BaseException, item: Mapping[str, Any]) -> None:
        """Persist a real provider attempt when the provider exposed identity."""
        request_hash = getattr(exc, "request_hash", None)
        if not request_hash:
            # Missing API keys and local validation failures happen before an
            # HTTP request; there is no provider call to record.
            return
        self.registry.record_provider_call(
            provider=str(getattr(exc, "provider", None) or getattr(self.resolver.provider, "provider", "unknown")),
            model=str(getattr(exc, "model", None) or getattr(self.resolver.provider, "model", "unknown")),
            request_hash=str(request_hash),
            response_hash=getattr(exc, "response_hash", None),
            source_hash=str(item.get("source_hash") or ""),
            status="FAILED",
            usage=getattr(exc, "usage", {}) or {},
            request_id=getattr(exc, "request_id", None),
            latency_ms=getattr(exc, "latency_ms", None),
            retry_count=int(getattr(exc, "retry_count", 0) or 0),
            error_code=str(getattr(exc, "code", type(exc).__name__)),
        )

    def process_once(self, *, limit: int = 50, worker_id: str = "localization-worker", run_id: str | None = None,
                    official_skus: Iterable[str] | None = None, queue_ids: Iterable[str] | None = None,
                    preclaimed: Iterable[Mapping[str, Any]] | None = None, attempt_factory=None,
                    candidate_sink=None, candidate_reconcile=None, outcome_sink=None, outcome_reconcile=None) -> QueueWorkerResult:
        if preclaimed is None:
            if attempt_factory is not None:
                raise ValueError('TRANSLATION_PRECLAIMED_SCOPE_REQUIRED')
            claimed = self.registry.claim_queue(
                limit=limit, worker_id=worker_id, run_id=run_id, official_skus=official_skus, queue_ids=queue_ids,
            )
        else:
            claimed = [dict(item) for item in preclaimed]
            ids = [str(item.get('queue_id') or '') for item in claimed]
            if (attempt_factory is None or not run_id or len(claimed) > limit or not all(ids) or
                len(ids) != len(set(ids)) or any(item.get('run_id') != run_id for item in claimed)):
                raise ValueError('TRANSLATION_PRECLAIMED_SCOPE_INVALID')
        if candidate_sink is not None and (preclaimed is None or attempt_factory is None or candidate_reconcile is None):
            raise ValueError('TRANSLATION_CANDIDATE_SINK_SCOPE_INVALID')
        if candidate_reconcile is not None and candidate_sink is None:
            raise ValueError('TRANSLATION_CANDIDATE_RECONCILE_SCOPE_INVALID')
        if preclaimed is not None and (candidate_sink is None or candidate_reconcile is None):
            raise ValueError('TRANSLATION_CANDIDATE_SINK_SCOPE_INVALID')
        if (outcome_sink is None) != (outcome_reconcile is None) or (outcome_sink is not None and candidate_sink is None):
            raise ValueError('TRANSLATION_OUTCOME_SINK_SCOPE_INVALID')
        completed = retried = failed = blocked = review_required = 0
        def durable_provider(item, phase):
            try:
                return attempt_factory(item, phase)
            except StorageError:
                raise
            except Exception as exc:
                raise StorageError('PROVIDER_ATTEMPT_EVIDENCE_ERROR') from exc
        for item in claimed:
            queue_id = str(item["queue_id"])
            original_provider = self.resolver.provider
            try:
                if outcome_reconcile is not None:
                    try:
                        previous = outcome_reconcile(dict(item))
                    except StorageError:
                        raise
                    except Exception as exc:
                        raise StorageError('QUEUE_OUTCOME_RECONCILE_FAILED') from exc
                    if previous.get('status') == 'ALREADY_COMMITTED':
                        prior_status = (previous.get('outcome_result') or {}).get('status')
                        if prior_status == 'BLOCKED': blocked += 1
                        elif prior_status == 'RETRY': retried += 1
                        elif prior_status == 'FAILED': failed += 1
                        else: raise StorageError('QUEUE_OUTCOME_RECONCILE_INVALID')
                        continue
                    if previous.get('status') != 'NOT_FOUND':
                        raise StorageError('QUEUE_OUTCOME_RECONCILE_INVALID')
                if candidate_reconcile is not None:
                    try:
                        reconciled = candidate_reconcile(dict(item))
                    except StorageError:
                        raise
                    except Exception as exc:
                        raise StorageError('CANDIDATE_RECONCILE_FAILED') from exc
                    if reconciled.get('status') == 'ALREADY_COMMITTED':
                        completed += 1
                        result = reconciled.get('candidate_result') or {}
                        if ((result.get('qa_evidence') or {}).get('canonical') or {}).get('status') == 'FAIL':
                            review_required += 1
                        continue
                    if reconciled.get('status') != 'NOT_FOUND':
                        raise StorageError('CANDIDATE_RECONCILE_INVALID')
                selected_attempt = None
                if attempt_factory is not None:
                    selected_attempt = durable_provider(item, 'initial')
                    self.resolver.provider = selected_attempt
                record = self._source_record(item)
                field_name = self._requested_field(item.get("requested_fields"))
                plan = self.resolver.engine.resolve(record)
                context = getattr(plan, "context", None)
                resolution = self.resolver.resolve_field(record, field_name, allow_provider=True, context=context)
                semantic_facts = tuple(getattr(plan, "semantic_facts", ()) or ())
                if not resolution.value:
                    if candidate_sink is not None:
                        if outcome_sink is None:
                            raise StorageError('QUEUE_OUTCOME_STAGING_REQUIRED:NO_RESOLUTION')
                        try:
                            outcome = outcome_sink(item=dict(item), cause='NO_RESOLUTION', attempt=selected_attempt,
                                                   resolution_source=resolution.source)
                        except StorageError:
                            raise
                        except Exception as exc:
                            raise StorageError('QUEUE_OUTCOME_STAGING_FAILED') from exc
                        if outcome.get('status') == 'COMMITTED_RECEIPT_PENDING':
                            raise StorageError('QUEUE_OUTCOME_RECEIPT_PENDING')
                        if outcome.get('status') not in {'COMMITTED','ALREADY_COMMITTED'} or (outcome.get('outcome_result') or {}).get('status') != 'BLOCKED':
                            raise StorageError('QUEUE_OUTCOME_RESULT_INVALID')
                        blocked += 1
                        continue
                    self.registry.block_queue(queue_id, "NO_RESOLUTION")
                    blocked += 1
                    continue
                terminology = tuple(resolution.provenance.get("terminology") or ())
                qa = guard_translation(SourceFacts.from_record(record), {field_name: resolution.value}, (field_name,), terminology=terminology, semantic_facts=semantic_facts, context=context)
                repair_source = resolution.source
                if qa["status"] != "PASS":
                    repair_attempt = durable_provider(item, 'repair') if attempt_factory is not None else getattr(self.resolver, "provider", None)
                    repaired = repair_field(
                        record, field_name, resolution.value,
                        repair_reason="TRANSLATION_QUEUE_QA_REPAIR",
                        provider=repair_attempt,
                        terminology=terminology,
                        semantic_facts=semantic_facts,
                        generation_semantic_facts=self.resolver.engine.generation_semantic_facts(SourceFacts.from_record(record)),
                        context=context,
                    )
                    resolution_value = repaired.value
                    qa = repaired.qa
                    repair_source = repaired.repair_source
                    if repair_source != 'deterministic':
                        selected_attempt = repair_attempt
                    if repaired.provenance:
                        resolution_provenance = dict(repaired.provenance)
                    else:
                        resolution_provenance = dict(resolution.provenance or {})
                else:
                    resolution_value = resolution.value
                    resolution_provenance = dict(resolution.provenance or {})
                if context is not None:
                    canonical = canonical_guard(context_for_field(context, field_name), {field_name: resolution_value}, production=False)
                else:
                    canonical = {"status": "NOT_REQUIRED", "findings": [], "runtime_blocking": False}
                resolution_provenance["canonical_qa"] = canonical
                def stage_qa_outcome(action, error, retry):
                    if outcome_sink is None:
                        raise StorageError('QUEUE_OUTCOME_STAGING_REQUIRED:QA')
                    prov = resolution_provenance
                    try:
                        result = outcome_sink(item=dict(item), cause='QA_REJECTION', action=action,
                            error=error[:1000], retry=retry, target=resolution_value, terminology=list(terminology),
                            provider={'provider':str(prov.get('provider') or repair_source),
                                      'model':str(prov.get('model') or prov.get('provider') or repair_source),
                                      'is_external':str(repair_source).lower() == 'qwen_mt',
                                      'request_hash':prov.get('request_hash'), 'response_hash':prov.get('response_hash'),
                                      'request_id':prov.get('request_id'), 'usage':prov.get('usage') or {},
                                      'retry_count':int(prov.get('retry_count', 0) or 0),
                                      'provenance':{**prov, 'resolution_source':str(repair_source).upper()},
                                      'terminology_version':str(prov.get('terminology_version') or '') or None},
                            attempt=selected_attempt)
                    except StorageError:
                        raise
                    except Exception as exc:
                        raise StorageError('QUEUE_OUTCOME_STAGING_FAILED') from exc
                    if result.get('status') == 'COMMITTED_RECEIPT_PENDING':
                        raise StorageError('QUEUE_OUTCOME_RECEIPT_PENDING')
                    if result.get('status') not in {'COMMITTED','ALREADY_COMMITTED'}:
                        raise StorageError('QUEUE_OUTCOME_RESULT_INVALID')
                    return (result.get('outcome_result') or {}).get('status')
                # Policy/terminology conflicts make the result indeterminate
                # and are genuine queue blockers.  Ordinary canonical style
                # violations remain durable revisions for human correction.
                if canonical.get("status") == "FAIL" and bool(canonical.get("runtime_blocking")):
                    if candidate_sink is not None:
                        status = stage_qa_outcome('BLOCK', ';'.join(str(f.get('rule_id') or 'CANONICAL_QA') for f in canonical.get('findings', [])), False)
                        if status != 'BLOCKED': raise StorageError('QUEUE_OUTCOME_RESULT_INVALID')
                        blocked += 1
                        continue
                    self.registry.block_queue(queue_id, ";".join(str(f.get("rule_id") or "CANONICAL_QA") for f in canonical.get("findings", [])))
                    blocked += 1
                    continue
                if qa["status"] != "PASS":
                    if candidate_sink is not None:
                        blocking = [f for f in qa.get('findings', []) if str(f.get('severity') or '').upper() in {'BLOCKER','ERROR'}]
                        action, error, retry = (('BLOCK', ';'.join(str(f.get('rule_id') or 'QA_FAILURE') for f in blocking), False)
                                                if blocking else ('FAIL','QA_RETRY_REQUIRED',True))
                        status = stage_qa_outcome(action, error, retry)
                        if status == 'BLOCKED': blocked += 1
                        elif status == 'RETRY': retried += 1
                        elif status == 'FAILED': failed += 1
                        else: raise StorageError('QUEUE_OUTCOME_RESULT_INVALID')
                        continue
                    blocking = [f for f in qa.get("findings", []) if str(f.get("severity") or "").upper() in {"BLOCKER", "ERROR"}]
                    if blocking:
                        self.registry.block_queue(queue_id, ";".join(str(f.get("rule_id") or "QA_FAILURE") for f in blocking))
                        blocked += 1
                    else:
                        self.registry.fail_queue(queue_id, "QA_RETRY_REQUIRED", retry=True)
                        retried += 1
                    continue
                provider_call_id = None
                provenance = resolution_provenance
                provenance["resolution_source"] = str(repair_source).upper()
                provider_name = str(provenance.get("provider") or repair_source)
                model = provenance.get("model")
                request_hash = provenance.get("request_hash")
                response_hash = provenance.get("response_hash")
                request_id = provenance.get("request_id")
                if candidate_sink is not None:
                    try:
                        candidate_sink(item=dict(item), target=resolution_value, terminology=list(terminology),
                            provider={'provider':provider_name, 'model':str(model or provider_name),
                                      'is_external':str(repair_source).lower() == 'qwen_mt',
                                      'request_hash':request_hash, 'response_hash':response_hash,
                                      'request_id':request_id, 'usage':provenance.get('usage') or {},
                                      'retry_count':int(provenance.get('retry_count', 0) or 0),
                                      'provenance':{**provenance, 'resolution_source':str(repair_source).upper()},
                                      'terminology_version':str(provenance.get('terminology_version') or '') or None},
                            attempt=selected_attempt)
                    except StorageError:
                        raise
                    except Exception as exc:
                        raise StorageError('CANDIDATE_STAGING_FAILED') from exc
                    completed += 1
                    if str(canonical.get('status') or 'NOT_REQUIRED') == 'FAIL':
                        review_required += 1
                    continue
                if str(repair_source).lower() == "qwen_mt" and request_hash:
                    provider_call_id = self.registry.record_provider_call(
                        provider=provider_name, model=str(model or provider_name),
                        request_hash=str(request_hash), response_hash=str(response_hash or ""),
                        source_hash=str(item["source_hash"]), status="COMPLETED",
                        usage=provenance.get("usage") or {}, request_id=request_id,
                        retry_count=int(provenance.get("retry_count", 0) or 0),
                    )
                canonical_status = str(canonical.get("status") or "NOT_REQUIRED")
                revision_id = self.registry.record_revision_for_sku(
                    str(item["official_sku"]), field_name, resolution_value,
                    source_hash=str(item["source_hash"]), provider=provider_name,
                    model=str(model) if model else None,
                    request_hash=str(request_hash) if request_hash else None,
                    response_hash=str(response_hash) if response_hash else None,
                    request_id=str(request_id) if request_id else None,
                    provider_call_id=provider_call_id,
                    provenance={**provenance, "resolution_source": str(repair_source).upper()},
                    terminology_version=str(provenance.get("terminology_version") or "") or None,
                    repair_reason="TRANSLATION_QUEUE_WORKER", qa_status=str(qa.get("status") or "FAIL"),
                    canonical_qa_status=canonical_status,
                    canonical_findings=tuple(canonical.get("findings") or ()),
                )
                # Persist both QA layers on the immutable revision.  Canonical
                # findings never turn a recoverable translation into a queue
                # failure, but they do force review and exclude approval.
                for finding in qa.get("findings") or ():
                    self.registry.record_finding(
                        revision_id, rule_id=str(finding.get("rule_id") or "QA_FAILURE"),
                        severity=str(finding.get("severity") or "HIGH"), field_name=field_name,
                        qa_layer="FACT", blocking=bool(finding.get("blocking", True)),
                        evidence=dict(finding.get("evidence") or {}),
                    )
                for finding in canonical.get("findings") or ():
                    self.registry.record_finding(
                        revision_id, rule_id=str(finding.get("rule_id") or "CANONICAL_QA"),
                        severity=str(finding.get("severity") or "HIGH"), field_name=field_name,
                        qa_layer="CANONICAL", blocking=bool(finding.get("blocking", True)),
                        evidence=dict(finding.get("evidence") or {}),
                    )
                if self.registry.complete_queue(queue_id):
                    completed += 1
                    if canonical_status == "FAIL":
                        review_required += 1
            except ProviderError as exc:
                if candidate_sink is not None:
                    if outcome_sink is None:
                        raise StorageError('QUEUE_OUTCOME_STAGING_REQUIRED:PROVIDER_ERROR') from exc
                    try:
                        result = outcome_sink(item=dict(item), error=exc, attempt=selected_attempt)
                    except StorageError:
                        raise
                    except Exception as error:
                        raise StorageError('QUEUE_OUTCOME_STAGING_FAILED') from error
                    status = (result.get('outcome_result') or {}).get('status')
                    if result.get('status') == 'COMMITTED_RECEIPT_PENDING':
                        raise StorageError('QUEUE_OUTCOME_RECEIPT_PENDING')
                    if result.get('status') not in {'COMMITTED','ALREADY_COMMITTED'}:
                        raise StorageError('QUEUE_OUTCOME_RESULT_INVALID')
                    if status == 'BLOCKED': blocked += 1
                    elif status == 'FAILED': failed += 1
                    else: raise StorageError('QUEUE_OUTCOME_RESULT_INVALID')
                    continue
                self._record_provider_failure(exc, item)
                if "PROTECTED_TOKEN" in str(exc.code).upper():
                    self.registry.block_queue(queue_id, f"{exc.code}:{exc}")
                    blocked += 1
                    continue
                retry = self.registry.fail_queue(queue_id, f"{exc.code}:{exc}", retry=bool(exc.retryable))
                if exc.retryable and retry:
                    retried += 1
                else:
                    failed += 1
            except ProtectedTokenError as exc:
                if candidate_sink is not None:
                    raise StorageError('QUEUE_OUTCOME_STAGING_REQUIRED:PROTECTED_TOKEN') from exc
                self.registry.block_queue(queue_id, f"PROTECTED_TOKEN:{exc}")
                blocked += 1
            except (ValueError, KeyError) as exc:
                if candidate_sink is not None:
                    raise StorageError('QUEUE_OUTCOME_STAGING_REQUIRED:SOURCE_ERROR') from exc
                # Missing source, stale source and deterministic data/QA
                # blockers must not be retried forever.
                self.registry.block_queue(queue_id, f"{type(exc).__name__}:{exc}")
                blocked += 1
            except sqlite3.OperationalError as exc:
                if candidate_sink is not None:
                    raise StorageError('QUEUE_OUTCOME_STAGING_REQUIRED:SQLITE') from exc
                retry = self.registry.fail_queue(queue_id, f"SQLITE_TRANSIENT:{exc}", retry=True)
                if retry:
                    retried += 1
                else:
                    failed += 1
            except StorageError as exc:
                # Uncertain durable attempts must stop the task.  In particular,
                # do not convert them to a retryable or terminal queue result.
                if attempt_factory is not None:
                    raise
                self.registry.fail_queue(queue_id, f"{type(exc).__name__}:{exc}", retry=False)
                failed += 1
            except Exception as exc:
                # Unknown program errors are terminal FAILED, not data RETRY.
                if candidate_sink is not None:
                    raise StorageError('QUEUE_OUTCOME_STAGING_REQUIRED:UNKNOWN') from exc
                self.registry.fail_queue(queue_id, f"{type(exc).__name__}:{exc}", retry=False)
                failed += 1
            finally:
                self.resolver.provider = original_provider
        return QueueWorkerResult(len(claimed), completed, retried, failed, blocked, review_required)


def process_translation_queue(registry: LocalizationRegistry, resolver: TranslationResolver, *, limit: int = 50,
                              worker_id: str = "localization-worker", official_skus: Iterable[str] | None = None,
                              queue_ids: Iterable[str] | None = None) -> dict[str, int]:
    return TranslationQueueWorker(registry, resolver).process_once(
        limit=limit, worker_id=worker_id, official_skus=official_skus, queue_ids=queue_ids,
    ).as_dict()
