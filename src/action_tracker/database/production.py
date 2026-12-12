"""SQLite V2 production transaction primitives.

The writer accepts a pre-computed CommitBundle. Collection and lifecycle code
remain outside this module; this module only persists an already QA-approved
bundle atomically.
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import sqlite3
import tempfile
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from .connection import connect
from .schema import migrate_v2
from ..operations.batch_staging import BatchStagingManager, commit_staged_transaction, require_managed_staging
from ..operations.recovery_registry import capture_delegated_registry
from ..services.hashing import localization_field_source_hashes, localization_source_hash
from ..services.normalization import normalize_official_text


class ProductionDatabaseError(RuntimeError):
    """Production DB identity, baseline or transaction validation failure."""


def _official_localization_value(row: Mapping[str, Any], field: str, kind: str) -> Any:
    # A stored baseline value is already the committed official projection.
    # Reprocessing legacy formatting during a failed detail fetch would create
    # an unobserved source change and falsely invalidate its Chinese binding.
    if str(row.get(f"{field}_source") or "").startswith("HISTORY_RETAINED:"):
        return row.get(field)
    return normalize_official_text(row.get(field), field=kind)


def supersede_older_export_sync(db: sqlite3.Connection, new_commit_id: str) -> None:
    """Move older retryable projections behind the new SQLite head.

    Successful historical projections remain valid evidence; only PENDING and
    FAILED rows can be superseded.  Callers must invoke this inside the same
    transaction that creates the new commit.
    """
    db.execute(
        "UPDATE export_sync SET status='SUPERSEDED', error=? "
        "WHERE commit_id<>? AND status IN ('PENDING','FAILED')",
        (f"SUPERSEDED_BY:{new_commit_id}", new_commit_id),
    )


@dataclass(frozen=True)
class CommitBundle:
    run_id: str
    observation_date: str
    qa_state: str
    current_products: tuple[dict[str, Any], ...] = ()
    localization_updates: tuple[dict[str, Any], ...] = ()
    lifecycle_updates: tuple[dict[str, Any], ...] = ()
    observations: tuple[dict[str, Any], ...] = ()
    price_events: tuple[dict[str, Any], ...] = ()
    event_events: tuple[dict[str, Any], ...] = ()
    review_rows: tuple[dict[str, Any], ...] = ()
    source_fact_versions: tuple[dict[str, Any], ...] = ()
    run_record: dict[str, Any] = field(default_factory=dict)
    snapshot_path: str | None = None
    snapshot_hash: str | None = None
    base_commit_id: str | None = None
    bundle_hash: str | None = None
    # Data Quality & Integrity V1 is an independent pre-commit signal.  It is
    # optional for legacy fixtures; when present, the production writer is
    # forbidden to commit BLOCKED/DEGRADED collections without an explicit
    # one-shot operator override recorded in the run evidence.
    collection_quality_state: str | None = None
    collection_quality_override: bool = False
    collection_quality_override_evidence: Mapping[str, Any] = field(default_factory=dict)
    # Daily collection bundles require a quality result before commit. Patch
    # and correction bundles can explicitly opt out of this collection gate.
    requires_collection_integrity: bool = False

    def resolved_hash(self) -> str:
        payload = {
            "run_id": self.run_id,
            "observation_date": self.observation_date,
            "qa_state": self.qa_state,
            "current_products": self.current_products,
            "localization_updates": self.localization_updates,
            "lifecycle_updates": self.lifecycle_updates,
            "observations": self.observations,
            "price_events": self.price_events,
            "event_events": self.event_events,
            "review_rows": self.review_rows,
            "source_fact_versions": self.source_fact_versions,
            "run_record": self.run_record,
            "snapshot_path": self.snapshot_path,
            "snapshot_hash": self.snapshot_hash,
            "base_commit_id": self.base_commit_id,
        }
        if self.collection_quality_state:
            payload["collection_quality_state"] = self.collection_quality_state
            payload["collection_quality_override"] = self.collection_quality_override
            payload["collection_quality_override_evidence"] = self.collection_quality_override_evidence
        payload["requires_collection_integrity"] = self.requires_collection_integrity
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":")).encode("utf-8")
        computed = hashlib.sha256(encoded).hexdigest()
        if self.bundle_hash and self.bundle_hash != computed:
            raise ProductionDatabaseError('DB_COMMIT_BUNDLE_HASH_MISMATCH')
        return computed


class ProductionWriter:
    """Single-writer SQLite V2 commit implementation.

    The database role is checked on every commit. Shadow mode is the only
    enabled production-safe role for this first implementation; PRIMARY can be
    enabled explicitly once cutover acceptance is complete.
    """

    def __init__(self, path: Path, *, role: str = "SHADOW", localization_drop_threshold: float = 0.5,
                 authorized_fact_review_service_actors: Iterable[str] = (),
                 staging: BatchStagingManager | None = None,
                 atomic_registry: bool = False, registry_baseline: dict | None = None,
                 replay_registry_delta: dict | None = None, registry_delta_limit: int = 128 * 1024**2) -> None:
        self.path = Path(path)
        self.role = role
        self.staging = staging
        if atomic_registry and (role != "PRIMARY" or staging is None):
            raise ProductionDatabaseError("ATOMIC_REGISTRY_REQUIRES_MANAGED_PRIMARY")
        self.atomic_registry = atomic_registry
        if (registry_baseline is not None or replay_registry_delta is not None) and not atomic_registry:
            raise ProductionDatabaseError('REGISTRY_DELTA_REQUIRES_ATOMIC_REGISTRY')
        if registry_baseline is not None and replay_registry_delta is not None:
            raise ProductionDatabaseError('REGISTRY_DELTA_SOURCE_AMBIGUOUS')
        if type(registry_delta_limit) is not int or registry_delta_limit < 1:
            raise ProductionDatabaseError('REGISTRY_DELTA_LIMIT_INVALID')
        self.registry_baseline = registry_baseline
        self.replay_registry_delta = replay_registry_delta
        self.registry_delta_limit = registry_delta_limit
        self.localization_drop_threshold = float(localization_drop_threshold)
        self.fact_review_service_actors = tuple(str(actor).strip() for actor in authorized_fact_review_service_actors)
        if any(not actor.startswith('service:') or '*' in actor for actor in self.fact_review_service_actors):
            raise ProductionDatabaseError('FACT_REVIEW_SERVICE_ACTOR_CONFIG_INVALID')
        if self.path.exists():
            try:
                with sqlite3.connect(self.path) as raw:
                    row = raw.execute("SELECT value FROM schema_metadata WHERE key='database_role'").fetchone()
            except sqlite3.OperationalError:
                row = None
            if row and str(row[0]) != role:
                raise ProductionDatabaseError("DB_ROLE_MISMATCH_REQUIRES_EXPLICIT_CUTOVER")
        migrate_v2(self.path, role=role)

    def commit(self, bundle: CommitBundle) -> str:
        field_only = bundle.run_record.get('commit_scope') == 'POSITIVE_FACTS_ONLY'
        if field_only and not bundle.requires_collection_integrity:
            raise ProductionDatabaseError('POSITIVE_FACTS_REQUIRE_COLLECTION_EVIDENCE')
        if bundle.qa_state not in {"PASS", "PASS_PRESENCE_ONLY"} and not field_only:
            raise ProductionDatabaseError("DB_COMMIT_QA_NOT_PASS")
        quality_state = str(bundle.collection_quality_state or "").upper()
        if bundle.requires_collection_integrity and not quality_state:
            raise ProductionDatabaseError("COLLECTION_QUALITY_EVIDENCE_MISSING")
        if quality_state == "COLLECTION_BLOCKED" and not field_only:
            raise ProductionDatabaseError("COLLECTION_QUALITY_BLOCKED")
        if quality_state == "COLLECTION_DEGRADED" and not field_only:
            if not bundle.collection_quality_override:
                raise ProductionDatabaseError("COLLECTION_QUALITY_DEGRADED_REQUIRES_OVERRIDE")
            from ..data_quality.collection.gates import validate_collection_override
            evidence = dict(bundle.collection_quality_override_evidence or {})
            expected_metrics_hash = str(bundle.run_record.get("collection_metrics_hash") or "")
            if not expected_metrics_hash or not validate_collection_override(evidence, run_id=bundle.run_id, metrics_hash=expected_metrics_hash):
                raise ProductionDatabaseError("COLLECTION_QUALITY_OVERRIDE_INVALID")
        if bundle.requires_collection_integrity:
            # The evaluated state/hash is persisted by the pre-commit quality
            # stage.  A missing hash is never accepted as a daily evidence
            # substitute, even when the state string says OK.
            if not str(bundle.run_record.get("collection_metrics_hash") or "").strip():
                raise ProductionDatabaseError("COLLECTION_QUALITY_EVIDENCE_MISSING")
        if not bundle.run_id or not bundle.observation_date:
            raise ProductionDatabaseError("DB_COMMIT_RUN_ID_OR_DATE_MISSING")
        now = datetime.now(timezone.utc).isoformat()
        commit_id = f"{bundle.observation_date}_{bundle.run_id}_{bundle.resolved_hash()[:12]}"
        registry = None
        if self.atomic_registry:
            from ..localization.registry.repository import LocalizationRegistry
            registry = LocalizationRegistry(self.path, role=self.role)
        with connect(self.path) as db:
            self._check_identity(db)
            try:
                db.execute("BEGIN IMMEDIATE")
                require_managed_staging(db, self.staging)
                existing = db.execute("SELECT commit_id FROM commit_batches WHERE run_id=?", (bundle.run_id,)).fetchone()
                if existing:
                    if existing[0] != commit_id:
                        raise ProductionDatabaseError("DB_COMMIT_RUN_ALREADY_EXISTS_WITH_DIFFERENT_BUNDLE")
                    if bundle.requires_collection_integrity:
                        self._validate_collection_quality_evidence(db, bundle)
                    from ..localization.history_recovery import validate_historical_import_resume
                    validate_historical_import_resume(bundle, authorized_service_actors=self.fact_review_service_actors)
                    db.commit()
                    return str(existing[0])
                latest = db.execute("SELECT commit_id FROM commit_batches WHERE status='COMMITTED' ORDER BY committed_at DESC LIMIT 1").fetchone()
                latest_id = str(latest[0]) if latest else None
                if bundle.requires_collection_integrity:
                    self._validate_collection_quality_evidence(db, bundle)
                if bundle.base_commit_id is not None and (bundle.base_commit_id or None) != latest_id:
                    raise ProductionDatabaseError("BASELINE_CHANGED_BEFORE_COMMIT")
                if field_only:
                    self._validate_positive_fact_scope(db, bundle)
                from ..data_quality.historical.variance import validate_commit as validate_fact_variance_commit
                validate_fact_variance_commit(db, bundle, authorized_service_actors=self.fact_review_service_actors)
                from ..localization.history_recovery import validate_historical_import_commit
                validate_historical_import_commit(db, bundle, authorized_service_actors=self.fact_review_service_actors)
                self._validate_field_commit_evidence(db, bundle)
                self._validate_localization_coverage(db, bundle)
                batch = None
                if self.staging is not None:
                    stage_payload = {"bundle": asdict(bundle), "recovery_format": 2}
                    with tempfile.TemporaryDirectory(prefix='action-registry-delta-') as scratch:
                        attachments = {}
                        if self.atomic_registry:
                            stage_payload = {"bundle": asdict(bundle), "recovery_format": 4}
                            if self.registry_baseline is None:
                                from ..operations.registry_state_fingerprint import registry_state_fingerprint
                                stage_payload['registry_prestate'] = registry_state_fingerprint(db)
                        if self.registry_baseline is not None:
                            from ..operations.registry_delta import write_registry_delta
                            from ..operations.storage_foundation import read_database
                            delta_path = Path(scratch) / 'registry-delta.jsonl'
                            with read_database(Path(self.registry_baseline['path']), immutable=True) as base:
                                base.execute('BEGIN')
                                delta = write_registry_delta(base, db, delta_path, max_bytes=self.registry_delta_limit)
                            stage_payload['registry_prestate'] = delta['target']
                            descriptor = {'sha256': delta['sha256'], 'size_bytes': delta['size_bytes'],
                                          'changed_rows': delta['changed_rows'],
                                          'base_backup_id': self.registry_baseline['backup_id'],
                                          'base_backup_sha256': self.registry_baseline['file_sha256']}
                            stage_payload.update(recovery_format=5, registry_delta=descriptor)
                            attachments[delta['sha256']] = delta_path
                        elif self.replay_registry_delta is not None:
                            descriptor = self.replay_registry_delta['descriptor']
                            stage_payload.update(recovery_format=5, registry_delta=descriptor)
                            attachments[descriptor['sha256']] = Path(self.replay_registry_delta['path'])
                        batch = self.staging.stage(
                            batch_id=bundle.run_id, source_type="COMMIT_BUNDLE",
                            base_commit_id=bundle.base_commit_id or "", payload=stage_payload,
                            qa_evidence={"qa_state": bundle.qa_state, "run_report": bundle.run_record,
                                         "collection_metrics": [dict(row) for row in db.execute(
                                             "SELECT * FROM collection_quality_metrics WHERE run_id=? "
                                             "ORDER BY metric_name,metric_scope", (bundle.run_id,)
                                         )] if bundle.requires_collection_integrity else []},
                            source_manifest={"snapshot": bundle.snapshot_path, "snapshot_hash": bundle.snapshot_hash,
                                             "bundle_hash": bundle.resolved_hash()}, attachments=attachments,
                        )
                    now = batch.created_at_utc
                self._insert_run(db, bundle, now)
                self._upsert_products(db, bundle.current_products, commit_id, now)
                self._upsert_localizations(db, bundle.localization_updates, commit_id, now)
                if not bundle.run_record.get("dry_run"):
                    self._record_detail_success(db, bundle.current_products, bundle.run_id, now=now)
                self._enqueue_missing_categories(db, bundle.localization_updates, bundle.current_products, now)
                self._insert_source_fact_versions(db, bundle.source_fact_versions, now)
                self._insert_observations(db, bundle.observations)
                self._upsert_lifecycle(db, bundle.lifecycle_updates, now)
                self._insert_prices(db, bundle.price_events, bundle.run_id)
                self._insert_events(db, bundle.event_events, bundle.run_id)
                self._insert_reviews(db, bundle.review_rows, bundle.run_id, now=now)
                db.execute(
                    "INSERT INTO run_evidence(run_id,snapshot_path,snapshot_hash,evidence_json) VALUES(?,?,?,?)",
                    (bundle.run_id, bundle.snapshot_path, bundle.snapshot_hash, json.dumps(bundle.run_record, ensure_ascii=False, sort_keys=True, default=str)),
                )
                db.execute(
                    "INSERT INTO commit_batches(commit_id,run_id,base_commit_id,bundle_hash,schema_version,started_at,committed_at,product_count,observation_count,price_event_count,event_count,snapshot_path,snapshot_hash,status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (commit_id, bundle.run_id, bundle.base_commit_id, bundle.resolved_hash(), "2.0.0", now, now,
                     len(bundle.current_products), len(bundle.observations), len(bundle.price_events), len(bundle.event_events),
                     bundle.snapshot_path, bundle.snapshot_hash, "COMMITTED"),
                )
                db.execute("INSERT INTO export_sync(commit_id,status) VALUES(?, 'PENDING')", (commit_id,))
                # Compatibility projections represent only the current DB
                # head.  Once a newer formal commit exists, an older pending
                # projection must never be rebuilt over the newer facts.
                supersede_older_export_sync(db, commit_id)
                self._validate_transaction(db, bundle, commit_id)
                if registry is not None:
                    from ..operations.registry import committed_registry_records
                    records = committed_registry_records(
                        {"storage": {"db_path": self.path.resolve()}}, source_run_id=bundle.run_id,
                        fact_commit_id=commit_id, business_date=bundle.observation_date, transaction=db)
                    registry.ingest_records(records, source_run_id=bundle.run_id,
                        observed_at=bundle.observation_date, replay_timestamp=now, transaction=db)
                commit_staged_transaction(db, batch, commit_id)
            except Exception:
                db.rollback()
                raise
        return commit_id

    @staticmethod
    def _validate_positive_fact_scope(db: sqlite3.Connection, bundle: CommitBundle) -> None:
        from ..qa.validator import validate_trusted_field_scope
        from ..localization.hashes import value_hash

        scope = bundle.run_record.get('trusted_field_scope')
        if not validate_trusted_field_scope(scope, run_id=bundle.run_id, business_date=bundle.observation_date):
            raise ProductionDatabaseError('POSITIVE_FACT_SCOPE_INVALID')
        if bundle.lifecycle_updates or bundle.event_events or bundle.price_events:
            raise ProductionDatabaseError('POSITIVE_FACTS_CANNOT_ADVANCE_LIFECYCLE_OR_EVENTS')
        authorized = {r['sku']: r for r in scope['rows']}
        products = {str(r.get('sku') or r.get('official_sku') or ''): r for r in bundle.current_products}
        if len(products) != len(bundle.current_products) or set(products) != set(authorized):
            raise ProductionDatabaseError('POSITIVE_FACT_SKU_SCOPE_MISMATCH')
        expected_new = {sku for sku in authorized if db.execute(
            'SELECT 1 FROM products WHERE official_sku=?', (sku,)).fetchone() is None}
        claimed_new = bundle.run_record.get('new_identity_skus', [])
        if (not isinstance(claimed_new, list) or any(not isinstance(sku, str) for sku in claimed_new)
                or len(set(claimed_new)) != len(claimed_new) or set(claimed_new) != expected_new):
            raise ProductionDatabaseError('POSITIVE_FACT_IDENTITY_ORIGIN_MISMATCH')
        observed = {str(o.get('sku') or o.get('official_sku') or '') for o in bundle.observations}
        if observed != set(authorized) or len(observed) != len(bundle.observations):
            raise ProductionDatabaseError('POSITIVE_FACT_OBSERVATION_SCOPE_MISMATCH')
        for observation in bundle.observations:
            if (observation.get('presence_state') != 'PRESENT'
                    or observation.get('observation_complete') not in (False, 0)
                    or observation.get('absence_capable') not in (False, 0)):
                raise ProductionDatabaseError('POSITIVE_FACTS_HAVE_NO_ABSENCE_AUTHORITY')
        text_columns = {'name_es': 'name', 'cat1_es': 'cat1', 'cat2_es': 'cat2',
                        'spec_es': 'spec', 'desc_es': 'description', 'details_es': 'details'}
        product_columns = {'current_price': 'current_price', 'original_price': 'original_price',
                           'unit_price': 'unit_price_raw', 'product_url': 'product_url', 'image_url': 'image_url'}
        frozen = {'status': 'status', 'consecutive_missing': 'consecutive_missing',
                  'first_seen_at': 'first_seen_at', 'last_seen_at': 'last_seen_at',
                  'action_new_badge': 'action_new_badge', 'promotion_active': 'promotion_active',
                  'sustainable_badge': 'sustainable_badge', 'name_zh': 'name_zh'}
        for sku, record in products.items():
            permission = authorized[sku]
            prior = db.execute('SELECT * FROM products WHERE official_sku=?', (sku,)).fetchone()
            if record.get('canonical_id') != permission['canonical_id'] or (prior and prior['canonical_id'] != permission['canonical_id']):
                raise ProductionDatabaseError('POSITIVE_FACT_IDENTITY_MISMATCH')
            if prior:
                for key, column in frozen.items():
                    aliases = {'first_seen_at': 'first_seen', 'last_seen_at': 'last_seen',
                               'action_new_badge': 'is_new_badge', 'promotion_active': 'promotion',
                               'sustainable_badge': 'sustainable'}
                    incoming = record.get(key, record.get(aliases.get(key, key)))
                    if key == 'consecutive_missing':
                        incoming = int(incoming or 0)
                    elif key in {'action_new_badge', 'promotion_active', 'sustainable_badge'}:
                        incoming = int(_to_bool(incoming))
                    if incoming != prior[column]:
                        raise ProductionDatabaseError('POSITIVE_FACT_LIFECYCLE_CHANGED:' + key)
            elif (record.get('status') != 'UNKNOWN' or record.get('first_seen_at')
                  or record.get('last_seen_at') or record.get('consecutive_missing', 0)):
                raise ProductionDatabaseError('POSITIVE_NEW_IDENTITY_MUST_BE_UNKNOWN')
            previous_es = db.execute("SELECT * FROM product_localizations WHERE official_sku=? AND language='es'", (sku,)).fetchone()
            for name in (*text_columns, *product_columns):
                value = record.get(name)
                if name in permission['fields']:
                    if value_hash(value) != permission['fields'][name]['value_hash']:
                        raise ProductionDatabaseError('POSITIVE_FACT_VALUE_HASH_MISMATCH')
                else:
                    if name in product_columns:
                        previous = prior[product_columns[name]] if prior else None
                    else:
                        previous = previous_es[text_columns[name]] if previous_es else (prior['name_es'] if prior and name == 'name_es' else None)
                    if value_hash(value) != value_hash(previous):
                        raise ProductionDatabaseError('POSITIVE_FACT_UNAUTHORIZED_FIELD:' + name)
            for issue in bundle.run_record.get('qa_issues') or []:
                if str(issue.get('sku') or '') == sku and (
                        (issue.get('level') == 'HARD_BLOCK' and issue.get('field_name') != 'presence')
                        or (issue.get('level') == 'FIELD_REVIEW' and issue.get('field_name') in permission['fields'])):
                    raise ProductionDatabaseError('POSITIVE_FACT_QA_NOT_READY')
        for row in bundle.localization_updates:
            sku = str(row.get('sku') or row.get('official_sku') or '')
            if sku not in products or row.get('language') != 'es':
                raise ProductionDatabaseError('POSITIVE_FACT_LOCALIZATION_SCOPE_MISMATCH')
            for name, column in text_columns.items():
                if value_hash(row.get(column)) != value_hash(products[sku].get(name)):
                    raise ProductionDatabaseError('POSITIVE_FACT_LOCALIZATION_VALUE_MISMATCH')
        reverse_fields = {v: k for k, v in text_columns.items()}
        for version in bundle.source_fact_versions:
            sku = str(version.get('sku') or version.get('official_sku') or '')
            if sku not in authorized or version.get('run_id') != bundle.run_id:
                raise ProductionDatabaseError('POSITIVE_FACT_VERSION_SCOPE_MISMATCH')
            for name, value in (version.get('facts') or {}).items():
                key = reverse_fields.get(name)
                if (key not in authorized[sku]['fields']
                        or value_hash(value.get('normalized')) != authorized[sku]['fields'][key]['value_hash']):
                    raise ProductionDatabaseError('POSITIVE_FACT_VERSION_VALUE_MISMATCH')

    @staticmethod
    def _validate_field_commit_evidence(db: sqlite3.Connection, bundle: CommitBundle) -> None:
        """Keep partial-field selections bound to values, observations and run."""
        from ..localization.hashes import value_hash
        rows = {str(r.get('sku') or r.get('official_sku') or ''): r for r in bundle.current_products}
        invalid = dict(bundle.run_record.get('price_observation_invalid') or {})
        invalid_fields = dict(bundle.run_record.get('price_field_observation_invalid') or {})
        if bundle.requires_collection_integrity:
            present = {str(o.get('sku') or o.get('official_sku') or '')
                       for o in bundle.observations if o.get('presence_state') == 'PRESENT'}
            expected = {sku for sku, row in rows.items() if not row.get('_historical_minimal')
                        and str(row.get('status') or 'CURRENT') == 'CURRENT'}
            if not expected.issubset(present):
                raise ProductionDatabaseError('CURRENT_PRODUCT_OBSERVATION_MISSING')
            for observation in bundle.observations:
                if observation.get('presence_state') != 'PRESENT':
                    continue
                sku = str(observation.get('sku') or observation.get('official_sku') or '')
                price = observation.get('current_price')
                if price is None and invalid.get(sku) is not True:
                    raise ProductionDatabaseError('PRICE_REVIEW_EVIDENCE_MISSING')
                if price is not None and (sku not in rows or price != rows[sku].get('current_price')):
                    raise ProductionDatabaseError('OBSERVATION_PRODUCT_PRICE_MISMATCH')
        for sku, row in rows.items():
            price_state = ((row.get('fact_field_provenance') or {}).get('current_price') or {}).get('state')
            if price_state in {'HISTORY_RETAINED', 'SOURCE_MISSING'} and invalid.get(sku) is not True:
                raise ProductionDatabaseError('PRICE_REVIEW_EVIDENCE_MISSING')
        seen = set()
        for result in bundle.run_record.get('field_commit_results') or []:
            sku, field = str(result.get('sku') or ''), str(result.get('field_name') or '')
            if ((sku, field) in seen or sku not in rows or
                    result.get('run_id') != bundle.run_id or
                    result.get('observation_date') != bundle.observation_date or
                    result.get('action') not in {'RETAIN_LAST_VALID', 'REVIEW_MISSING'} or
                    result.get('committed_hash') != value_hash(rows[sku].get(field))):
                raise ProductionDatabaseError('FIELD_COMMIT_EVIDENCE_MISMATCH')
            seen.add((sku, field))
            price_columns = {'current_price': 'current_price', 'original_price': 'original_price',
                             'unit_price': 'unit_price_raw'}
            if field in price_columns:
                previous = db.execute('SELECT ' + price_columns[field] +
                                      ' FROM products WHERE official_sku=?', (sku,)).fetchone()
                if result['committed_hash'] != value_hash(previous[0] if previous else None):
                    raise ProductionDatabaseError('LAST_VALID_PRICE_RETENTION_MISMATCH')
            else:
                spanish_columns = {'name_es': 'name', 'cat1_es': 'cat1', 'cat2_es': 'cat2',
                                   'spec_es': 'spec', 'desc_es': 'description', 'details_es': 'details'}
                if field in spanish_columns:
                    previous = db.execute('SELECT ' + spanish_columns[field] +
                        " FROM product_localizations WHERE official_sku=? AND language='es'", (sku,)).fetchone()
                    if field == 'name_es' and (not previous or previous[0] in (None, '')):
                        previous = db.execute('SELECT name_es FROM products WHERE official_sku=?', (sku,)).fetchone()
                elif field in {'product_url', 'image_url'}:
                    previous = db.execute('SELECT ' + field + ' FROM products WHERE official_sku=?', (sku,)).fetchone()
                else:
                    raise ProductionDatabaseError('FIELD_REVIEW_SCOPE_INVALID')
                if result['committed_hash'] != value_hash(previous[0] if previous else None):
                    raise ProductionDatabaseError('LAST_VALID_FIELD_RETENTION_MISMATCH')
        for issue in bundle.run_record.get('qa_issues') or []:
            if (bundle.run_record.get('commit_scope') == 'POSITIVE_FACTS_ONLY'
                    and str(issue.get('sku') or '') not in rows):
                continue
            if issue.get('level') == 'FIELD_REVIEW' and (
                    str(issue.get('sku') or ''), str(issue.get('field_name') or '')) not in seen:
                raise ProductionDatabaseError('FIELD_REVIEW_SELECTION_MISSING')
            if issue.get('level') == 'FIELD_REVIEW':
                receipt = next(result for result in bundle.run_record['field_commit_results']
                               if str(result.get('sku') or '') == str(issue.get('sku') or '')
                               and str(result.get('field_name') or '') == str(issue.get('field_name') or ''))
                if receipt.get('attempted_hash') != issue.get('source_hash'):
                    raise ProductionDatabaseError('FIELD_REVIEW_SOURCE_HASH_MISMATCH')
        if any(field == 'current_price' and invalid.get(sku) is not True for sku, field in seen):
            raise ProductionDatabaseError('PRICE_REVIEW_EVIDENCE_MISSING')
        for sku, flags in invalid_fields.items():
            if (sku not in rows or not isinstance(flags, dict)
                    or any(field not in {'original_price', 'unit_price'} or flag is not True
                           or (sku, field) not in seen for field, flag in flags.items())):
                raise ProductionDatabaseError('PRICE_FIELD_REVIEW_EVIDENCE_MISSING')
        for sku, row in rows.items():
            for field in ('original_price', 'unit_price'):
                state = ((row.get('fact_field_provenance') or {}).get(field) or {}).get('state')
                if (state in {'HISTORY_RETAINED', 'SOURCE_MISSING'} and invalid.get(sku) is not True
                        and (invalid_fields.get(sku) or {}).get(field) is not True):
                    raise ProductionDatabaseError('PRICE_FIELD_REVIEW_EVIDENCE_MISSING')
        for sku, flag in invalid.items():
            if flag is not True or (sku, 'current_price') not in seen:
                raise ProductionDatabaseError('PRICE_REVIEW_EVIDENCE_MISSING')
            if any(str(o.get('sku') or o.get('official_sku') or '') == sku and
                   o.get('current_price') is not None for o in bundle.observations):
                raise ProductionDatabaseError('UNVERIFIED_CURRENT_OBSERVATION_PRICE')
            if any(str(p.get('sku') or p.get('official_sku') or '') == sku for p in bundle.price_events):
                raise ProductionDatabaseError('UNVERIFIED_CURRENT_PRICE_EVENT')

    @staticmethod
    def _validate_collection_quality_evidence(db: sqlite3.Connection, bundle: CommitBundle) -> None:
        """Bind the commit to the exact persisted collection-quality evidence.

        The evaluator owns calculation and persistence.  The writer only
        verifies, inside its transaction, that the required rows, state marker
        and deterministic semantic hash still agree with the commit bundle.
        """
        from ..data_quality.collection.metrics import collection_metrics_hash

        try:
            rows = [dict(row) for row in db.execute(
                "SELECT * FROM collection_quality_metrics WHERE run_id=? ORDER BY metric_name,metric_scope",
                (bundle.run_id,),
            ).fetchall()]
        except sqlite3.OperationalError as exc:
            raise ProductionDatabaseError("COLLECTION_QUALITY_EVIDENCE_MISSING") from exc

        required = ("listing_unique", "current_valid", "successful_category_count")
        values = {str(row.get("metric_name") or ""): row for row in rows}
        missing = [
            name for name in required
            if name not in values
            or values[name].get("metric_value") is None
            or str(values[name].get("gate_status") or "").upper() == "UNAVAILABLE"
        ]
        if missing and bundle.run_record.get('commit_scope') != 'POSITIVE_FACTS_ONLY':
            raise ProductionDatabaseError("COLLECTION_REQUIRED_METRIC_MISSING:" + ",".join(missing))

        state_rows = [row for row in rows if str(row.get("metric_name") or "") == "__collection_state"]
        if not state_rows:
            raise ProductionDatabaseError("COLLECTION_QUALITY_EVIDENCE_MISSING")
        if len(state_rows) != 1:
            raise ProductionDatabaseError("COLLECTION_QUALITY_EVIDENCE_MULTIPLE_STATE_MARKERS")
        state_row = state_rows[0]
        expected_state = str(bundle.collection_quality_state or "").upper()
        persisted_states = [
            str(state_row.get("metric_scope") or "").upper(),
            str(state_row.get("metric_value") or "").upper(),
            str(state_row.get("gate_status") or "").upper(),
        ]
        if not expected_state or any(value and value != expected_state for value in persisted_states):
            raise ProductionDatabaseError("COLLECTION_QUALITY_STATE_MISMATCH")

        raw_evidence = state_row.get("evidence_json")
        try:
            marker_evidence = json.loads(raw_evidence or "{}") if isinstance(raw_evidence, str) else raw_evidence
        except (TypeError, ValueError) as exc:
            raise ProductionDatabaseError("COLLECTION_QUALITY_EVIDENCE_MISSING") from exc
        if not isinstance(marker_evidence, Mapping):
            raise ProductionDatabaseError("COLLECTION_QUALITY_EVIDENCE_MISSING")
        expected_hash = str(bundle.run_record.get("collection_metrics_hash") or "").strip()
        marker_hash = str(marker_evidence.get("metrics_hash") or "").strip()
        if not expected_hash or not marker_hash:
            raise ProductionDatabaseError("COLLECTION_QUALITY_EVIDENCE_MISSING")
        if marker_hash != expected_hash:
            raise ProductionDatabaseError("COLLECTION_QUALITY_HASH_MISMATCH")
        if ('qa_issues' in marker_evidence and
                marker_evidence['qa_issues'] != list(bundle.run_record.get('qa_issues') or [])):
            raise ProductionDatabaseError('COLLECTION_FIELD_REVIEW_EVIDENCE_MISMATCH')
        if bundle.run_record.get('commit_scope') == 'POSITIVE_FACTS_ONLY':
            if (marker_evidence.get('trusted_field_scope') != bundle.run_record.get('trusted_field_scope')
                    or marker_evidence.get('qa_state') != bundle.qa_state):
                raise ProductionDatabaseError('POSITIVE_FACT_COLLECTION_SCOPE_MISMATCH')
        persisted_hash = collection_metrics_hash(row for row in rows if str(row.get("metric_name") or "") != "__collection_state")
        if persisted_hash != expected_hash:
            raise ProductionDatabaseError("COLLECTION_QUALITY_HASH_MISMATCH")

    def _validate_localization_coverage(self, db: sqlite3.Connection, bundle: CommitBundle) -> None:
        """Reject catastrophic localization coverage loss before any write.

        A compatibility projection bug can otherwise turn a complete baseline
        into thousands of empty fields while Presence QA still passes.  This
        compares the existing PRIMARY rows with the incoming bundle and only
        blocks a material drop; ordinary single-SKU changes remain allowed.
        """
        current_skus = {
            str(row.get("sku") or row.get("official_sku") or "").strip()
            for row in bundle.current_products
            if not row.get("_historical_minimal") and str(row.get("sku") or row.get("official_sku") or "").strip()
        }
        if not current_skus:
            return
        incoming: dict[tuple[str, str], dict[str, Any]] = {}
        for row in bundle.localization_updates:
            sku = str(row.get("sku") or row.get("official_sku") or "").strip()
            language = str(row.get("language") or "zh").strip()
            if sku in current_skus and language in {"es", "zh"}:
                incoming[(sku, language)] = row
        if not incoming:
            return
        existing_rows = db.execute(
            "SELECT official_sku,language,cat1,cat2,spec,description,details "
            "FROM product_localizations WHERE language IN ('es','zh')"
        ).fetchall()
        existing: dict[tuple[str, str], sqlite3.Row] = {
            (str(row[0]), str(row[1])): row for row in existing_rows if str(row[0]) in current_skus
        }
        field_pairs = (("cat1", "cat1"), ("cat2", "cat2"), ("spec", "spec"),
                       ("description", "description"), ("details", "details"))
        for language in ("es", "zh"):
            for db_field, incoming_field in field_pairs:
                old_count = sum(1 for (sku, lang), row in existing.items()
                                if lang == language and row[2 + field_pairs.index((db_field, incoming_field))] not in (None, ""))
                # The localization upsert has field-preserving semantics for
                # an existing Chinese row: a daily fact observation carries
                # an empty zh placeholder, but it must retain the previously
                # approved/current Chinese value.  Coverage validation must
                # evaluate the effective post-merge value, rather than count
                # only non-empty incoming placeholders (which made every
                # production Workflow V2 fact commit look like a wipe).
                field_index = 2 + field_pairs.index((db_field, incoming_field))
                new_count = 0
                for sku in current_skus:
                    prior = existing.get((sku, language))
                    candidate = incoming.get((sku, language))
                    if candidate is None:
                        value = prior[field_index] if prior is not None else None
                    elif language == "zh" and prior is not None:
                        value = prior[field_index]
                    else:
                        value = candidate.get(incoming_field)
                    if value not in (None, ""):
                        new_count += 1
                if old_count and (old_count - new_count) / old_count > self.localization_drop_threshold:
                    raise ProductionDatabaseError(
                        f"DB_LOCALIZATION_COVERAGE_REGRESSION:{language}.{db_field}:{old_count}->{new_count}"
                    )

    def _check_identity(self, db: sqlite3.Connection) -> None:
        values = {row[0]: row[1] for row in db.execute("SELECT key,value FROM schema_metadata")}
        if values.get("schema_family") != "ACTION_SQLITE_DATA" or values.get("schema_version") != "2.0.0":
            raise ProductionDatabaseError("DB_SCHEMA_IDENTITY_MISMATCH")
        if values.get("database_role") not in {"SHADOW", "PRIMARY"}:
            raise ProductionDatabaseError("DB_ROLE_INVALID")
        if values.get("database_role") == "PRIMARY" and self.role != "PRIMARY":
            raise ProductionDatabaseError("DB_PRIMARY_REQUIRES_PRIMARY_WRITER")

    @staticmethod
    def _insert_run(db: sqlite3.Connection, bundle: CommitBundle, now: str) -> None:
        r = bundle.run_record
        db.execute(
            "INSERT INTO runs(run_id,run_date,status,qa_state,dry_run,started_at,ended_at,schema_version) VALUES(?,?,?,?,?,?,?,?)",
            (bundle.run_id, bundle.observation_date, "COMMITTED", bundle.qa_state, int(bool(r.get("dry_run", False))),
             r.get("started_at") or now, r.get("finished_at") or now, "2.0.0"),
        )

    @staticmethod
    def _record_detail_success(db: sqlite3.Connection, rows: Iterable[dict[str, Any]], run_id: str, *, now: str | None = None) -> None:
        """Persist only actual successful detail evidence in the fact transaction."""
        for row in rows:
            sku = str(row.get("official_sku") or row.get("sku") or "")
            if row.get("detail_status") in {"PENDING", "ACCESS_INTERRUPTED"}:
                timestamp = datetime.fromisoformat(now).astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S') if now else datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
                db.execute("""INSERT INTO product_detail_state(official_sku,detail_status,updated_at) VALUES(?,?,?)
                    ON CONFLICT(official_sku) DO UPDATE SET detail_status=excluded.detail_status,updated_at=excluded.updated_at""",
                           (sku, row["detail_status"], timestamp))
                continue
            if row.get("detail_fields_source") != "DETAIL_CURRENT_RUN" or row.get("detail_status") != "COMPLETE":
                continue
            stamp = str(row.get("detail_last_success_at") or "")
            if not stamp:
                raise ProductionDatabaseError("DETAIL_SUCCESS_TIMESTAMP_MISSING")
            datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            db.execute("""INSERT INTO product_detail_state(official_sku,detail_last_success_at,detail_last_success_run_id,detail_source_hash,detail_status,updated_at)
                VALUES(?,?,?,?, 'COMPLETE',?) ON CONFLICT(official_sku) DO UPDATE SET detail_last_success_at=excluded.detail_last_success_at,
                detail_last_success_run_id=excluded.detail_last_success_run_id,detail_source_hash=excluded.detail_source_hash,
                detail_status='COMPLETE',updated_at=excluded.updated_at""", (sku, stamp, run_id, localization_source_hash(row), stamp))

    @staticmethod
    def _upsert_products(db: sqlite3.Connection, rows: Iterable[dict[str, Any]], commit_id: str, now: str) -> None:
        # Use the staged batch timestamp instead of SQLite wall-clock time.
        # The latter changes on restore/replay and corrupts exact fingerprints.
        created_at = datetime.fromisoformat(now).astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        for r in rows:
            sku = str(r.get("official_sku") or r.get("sku") or "").strip()
            if not sku:
                raise ProductionDatabaseError("DB_PRODUCT_SKU_MISSING")
            cid = str(r.get("canonical_id") or f"ACT{sku.zfill(7)}")
            if r.get("_historical_minimal"):
                # Existing historical identities already hold their official
                # facts.  A minimal lifecycle-only row must never null out
                # those facts or reset badges/prices during an absence run.
                if db.execute("SELECT 1 FROM products WHERE official_sku=?", (sku,)).fetchone():
                    # Keep the product projection's status in lockstep with
                    # lifecycle_state while preserving all official facts.
                    # Without this narrow update, a missing/offline SKU could
                    # remain visible to CURRENT exports indefinitely.
                    db.execute(
                        "UPDATE products SET status=?, consecutive_missing=?, last_checked_at=?, updated_at=? WHERE official_sku=?",
                        (r.get("status") or "HISTORICAL", int(r.get("consecutive_missing", 0) or 0), r.get("last_checked_at", now), now, sku),
                    )
                    continue
            current_price = r.get("current_price")
            original_price = r.get("original_price")
            # An original price is meaningful only for a real promotion.  A
            # missing detail-page node must not become an equal original price
            # and make every regular product look discounted.
            try:
                retained_original = ((r.get('fact_field_provenance') or {}).get('original_price') or {}).get('state') in {'HISTORY_RETAINED', 'SOURCE_MISSING'}
                if (not retained_original and current_price is not None and original_price is not None
                        and float(original_price) <= float(current_price)):
                    original_price = None
            except (TypeError, ValueError):
                pass
            db.execute(
                """INSERT INTO products(canonical_id,official_sku,name_es,name_zh,current_price,original_price,unit_price_raw,raw_badges,
                action_new_badge,promotion_active,sustainable_badge,status,consecutive_missing,product_url,image_url,first_seen_at,
                last_seen_at,last_checked_at,source_hash,updated_at,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(official_sku) DO UPDATE SET canonical_id=excluded.canonical_id,name_es=excluded.name_es,name_zh=excluded.name_zh,
                current_price=excluded.current_price,original_price=excluded.original_price,unit_price_raw=excluded.unit_price_raw,
                raw_badges=excluded.raw_badges,action_new_badge=excluded.action_new_badge,promotion_active=excluded.promotion_active,
                sustainable_badge=excluded.sustainable_badge,status=excluded.status,consecutive_missing=excluded.consecutive_missing,
                product_url=excluded.product_url,image_url=excluded.image_url,first_seen_at=excluded.first_seen_at,last_seen_at=excluded.last_seen_at,
                last_checked_at=excluded.last_checked_at,source_hash=excluded.source_hash,updated_at=excluded.updated_at""",
                (cid, sku, r.get("name_es"), r.get("name_zh"), current_price, original_price, r.get("unit_price_raw", r.get("unit_price")),
                 r.get("raw_badges", r.get("raw_tags")), int(_to_bool(r.get("action_new_badge", r.get("is_new_badge", False)))),
                 int(_to_bool(r.get("promotion_active", r.get("promotion", False)))), int(_to_bool(r.get("sustainable_badge", r.get("sustainable", False)))),
                 r.get("status", "ACTIVE"), int(r.get("consecutive_missing", 0) or 0), r.get("product_url"), r.get("image_url"),
                 r.get("first_seen_at", r.get("first_seen")), r.get("last_seen_at", r.get("last_seen")), r.get("last_checked_at", now), r.get("source_hash"), now, created_at),
            )

    @staticmethod
    def _upsert_localizations(db: sqlite3.Connection, rows: Iterable[dict[str, Any]], commit_id: str, now: str) -> None:
        materialized = [dict(row) for row in rows]
        same_batch_es: dict[str, dict[str, Any]] = {}
        for item in materialized:
            if str(item.get("language") or "zh") != "es":
                continue
            item_sku = str(item.get("official_sku") or item.get("sku") or "").strip()
            if item_sku:
                source = {
                    "name_es": item.get("name"), "cat1_es": item.get("cat1"),
                    "cat2_es": item.get("cat2"),
                    "spec_es": _official_localization_value(item, "spec", "spec"),
                    "desc_es": _official_localization_value(item, "description", "description"),
                    "details_es": _official_localization_value(item, "details", "details"),
                }
                same_batch_es[item_sku] = {
                    **source,
                    "source_hash": localization_source_hash(source),
                    **{f"{field}_source_hash": value for field, value in localization_field_source_hashes(source).items()},
                }
        explicit_zh = {str(row.get('sku') or row.get('official_sku') or '')
                       for row in materialized if row.get('language') == 'zh'}
        for sku, source in same_batch_es.items():
            if sku not in explicit_zh and db.execute(
                    "SELECT 1 FROM product_localizations WHERE official_sku=? AND language='zh'", (sku,)).fetchone():
                # Existing field-preserving Chinese upsert performs freshness
                # invalidation without introducing any new target or approval.
                materialized.append({'sku': sku, 'language': 'zh',
                    'source_hash': source['source_hash'],
                    **{key: value for key, value in source.items() if key.endswith('_source_hash')}})
        for r in materialized:
            sku = str(r.get("official_sku") or r.get("sku") or "").strip()
            language = str(r.get("language") or "zh")
            incoming = dict(r)
            if language == "es":
                previous = db.execute(
                    "SELECT name,cat1,cat2,spec,description,details FROM product_localizations "
                    "WHERE official_sku=? AND language='es'", (sku,),
                ).fetchone()
                if previous is not None:
                    for index, field in enumerate(("name", "cat1", "cat2", "spec", "description", "details")):
                        if (str(incoming.get(f"{field}_source") or "").startswith("HISTORY_RETAINED:")
                                and incoming.get(field) != previous[index]):
                            raise ProductionDatabaseError(f"DB_HISTORY_RETAINED_VALUE_CHANGED:{sku}:{field}")
                for field, kind in (("spec", "spec"), ("description", "description"), ("details", "details")):
                    incoming[field] = _official_localization_value(incoming, field, kind)
                incoming["source_hash"] = localization_source_hash({
                    "name_es": incoming.get("name"),
                    "cat1_es": incoming.get("cat1"),
                    "cat2_es": incoming.get("cat2"),
                    "spec_es": incoming.get("spec"),
                    "desc_es": incoming.get("description"),
                    "details_es": incoming.get("details"),
                })
                source = same_batch_es[sku]
                for field in ("name", "cat1", "cat2", "spec", "description", "details"):
                    incoming[f"{field}_source_hash"] = source[f"{field}_source_hash"]
            if language == "zh":
                source = same_batch_es.get(sku)
                if source is None:
                    es_row = db.execute(
                        "SELECT name,cat1,cat2,spec,description,details FROM product_localizations "
                        "WHERE official_sku=? AND language='es'", (sku,),
                    ).fetchone()
                    if es_row is not None:
                        source = {
                            "name_es": es_row[0], "cat1_es": es_row[1], "cat2_es": es_row[2],
                            "spec_es": es_row[3], "desc_es": es_row[4], "details_es": es_row[5],
                        }
                        source["source_hash"] = localization_source_hash(source)
                        source.update({f"{field}_source_hash": value for field, value in localization_field_source_hashes(source).items()})
                if source is not None:
                    incoming["source_hash"] = incoming.get("source_hash") or source.get("source_hash")
                    for field in ("name", "cat1", "cat2", "spec", "description", "details"):
                        key = f"{field}_source_hash"
                        incoming[key] = incoming.get(key) or source.get(key)
                existing_row = db.execute(
                    "SELECT name,cat1,cat2,spec,unit_price,description,details,source,review_status,source_hash,resolution_status,name_source,cat1_source,cat2_source,spec_source,unit_price_source,description_source,details_source,freshness_status,approved_by,approved_at,applied_commit_id,last_commit_id,updated_at FROM product_localizations WHERE official_sku=? AND language='zh'",
                    (sku,),
                ).fetchone()
                if existing_row is not None:
                    existing = dict(existing_row)
                    incoming_hash = str(incoming.get("source_hash") or "")
                    existing_hash = str(existing.get("source_hash") or "")
                    field_state: dict[str, dict[str, Any]] = {}
                    for provenance_table in ("localization_fields", "localization_field_provenance"):
                        try:
                            rows = db.execute(
                                f"SELECT field_name,source_hash,freshness_status,review_status FROM {provenance_table} "
                                "WHERE official_sku=? AND language='zh'", (sku,),
                            ).fetchall()
                        except sqlite3.OperationalError:
                            rows = []
                        for row in rows:
                            field_state.setdefault(str(row[0]), {
                                "source_hash": row[1], "freshness_status": row[2], "review_status": row[3],
                            })
                        if field_state:
                            break
                    fields = ("name", "cat1", "cat2", "spec", "description", "details")
                    changed_fields: list[str] = []
                    for field in fields:
                        current_field_hash = str(incoming.get(f"{field}_source_hash") or "")
                        old_field_hash = str((field_state.get(field) or {}).get("source_hash") or "")
                        if current_field_hash and old_field_hash:
                            if current_field_hash != old_field_hash:
                                changed_fields.append(field)
                        elif existing_hash and incoming_hash and existing_hash != incoming_hash:
                            # Legacy rows without field-scoped provenance use
                            # the safe aggregate fallback.
                            changed_fields.append(field)
                    # Daily fact commit is not a localization Apply. Preserve
                    # Chinese text and historical approval evidence, while
                    # binding the current projection to today's ES source.
                    for key in ("name", "cat1", "cat2", "spec", "description", "details", "resolution_status", "review_status", "name_source", "cat1_source", "cat2_source", "spec_source", "unit_price_source", "description_source", "details_source", "approved_by", "approved_at", "applied_commit_id", "last_commit_id", "updated_at"):
                        if existing.get(key) is not None:
                            incoming[key] = existing[key]
                    if source is not None and incoming_hash:
                        incoming["source_hash"] = incoming_hash
                    elif source is None and existing_hash:
                        # Legacy/manual localization-only bundles do not carry
                        # an authoritative ES row. Preserve their established
                        # aggregate binding while keeping the stale marker.
                        incoming["source_hash"] = existing_hash
                    aggregate_hash_unchanged = bool(
                        source is not None and incoming_hash and existing_hash
                        and incoming_hash == existing_hash
                    )
                    for field in fields:
                        prior = field_state.get(field) or {}
                        incoming[f"{field}_freshness_status"] = (
                            "STALE" if field in changed_fields else
                            "STALE" if str(prior.get("freshness_status") or "").upper() == "STALE" else
                            "CURRENT" if aggregate_hash_unchanged else
                            prior.get("freshness_status") or ("STALE" if str(existing.get("freshness_status") or "").upper() == "STALE" else "CURRENT")
                        )
                    incoming["freshness_status"] = (
                        "STALE" if changed_fields or any(
                            incoming.get(f"{field}_freshness_status") == "STALE" for field in fields) else
                        "CURRENT" if aggregate_hash_unchanged else
                        ("STALE" if str(existing.get("freshness_status") or "").upper() == "STALE" else "CURRENT")
                    )
            db.execute(
                """INSERT INTO product_localizations(official_sku,language,name,cat1,cat2,spec,unit_price,description,details,source,review_status,updated_at,last_commit_id,
                 source_hash,resolution_status,name_source,cat1_source,cat2_source,spec_source,unit_price_source,description_source,details_source,freshness_status,approved_by,approved_at,applied_commit_id)
                 VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                 ON CONFLICT(official_sku,language) DO UPDATE SET name=excluded.name,cat1=excluded.cat1,cat2=excluded.cat2,spec=excluded.spec,
                 unit_price=excluded.unit_price,description=excluded.description,details=excluded.details,source=excluded.source,review_status=excluded.review_status,
                 updated_at=excluded.updated_at,last_commit_id=excluded.last_commit_id,source_hash=excluded.source_hash,
                 resolution_status=excluded.resolution_status,name_source=excluded.name_source,cat1_source=excluded.cat1_source,
                 cat2_source=excluded.cat2_source,spec_source=excluded.spec_source,unit_price_source=excluded.unit_price_source,description_source=excluded.description_source,
                 details_source=excluded.details_source,freshness_status=excluded.freshness_status,approved_by=excluded.approved_by,
                 approved_at=excluded.approved_at,applied_commit_id=excluded.applied_commit_id""",
                 (sku, language, incoming.get("name"), incoming.get("cat1"), incoming.get("cat2"), incoming.get("spec"), incoming.get("unit_price"), incoming.get("description"), incoming.get("details"),
                  incoming.get("source"), incoming.get("review_status"), incoming.get("updated_at") or now, incoming.get("last_commit_id") or commit_id, incoming.get("source_hash"),
                  incoming.get("resolution_status"), incoming.get("name_source"), incoming.get("cat1_source"), incoming.get("cat2_source"),
                  incoming.get("spec_source"), incoming.get("unit_price_source"), incoming.get("description_source"), incoming.get("details_source"), incoming.get("freshness_status"),
                 incoming.get("approved_by"), incoming.get("approved_at"), incoming.get("applied_commit_id") or commit_id),
            )
            from .provenance import sync_localization_field_provenance
            provenance_row = dict(incoming)
            if language == "es":
                provenance_row.update({
                    "name_es": incoming.get("name"), "cat1_es": incoming.get("cat1"),
                    "cat2_es": incoming.get("cat2"), "spec_es": incoming.get("spec"),
                    "desc_es": incoming.get("description"), "details_es": incoming.get("details"),
                })
            elif language == "zh":
                source = same_batch_es.get(sku)
                if source is None:
                    es_row = db.execute(
                        "SELECT name,cat1,cat2,spec,description,details FROM product_localizations "
                        "WHERE official_sku=? AND language='es'", (sku,),
                    ).fetchone()
                    if es_row is not None:
                        source = {
                            "name_es": es_row[0], "cat1_es": es_row[1], "cat2_es": es_row[2],
                            "spec_es": es_row[3], "desc_es": es_row[4], "details_es": es_row[5],
                        }
                if source is not None:
                    provenance_row.update(source)
            sync_localization_field_provenance(db, provenance_row, commit_id=commit_id, now=now)

    @staticmethod
    def _insert_source_fact_versions(db: sqlite3.Connection, rows: Iterable[dict[str, Any]], now: str) -> None:
        """Append raw/normalized official facts when a daily bundle provides them."""
        tables = {str(row[0]) for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        table = "product_fact_versions" if "product_fact_versions" in tables else (
            "source_fact_versions" if "source_fact_versions" in tables else None
        )
        if table is None:
            return
        for row in rows:
            sku = str(row.get("official_sku") or row.get("sku") or "").strip()
            run_id = str(row.get("run_id") or "").strip()
            source_name = str(row.get("source_name") or "daily").strip()
            if not sku or not run_id:
                raise ProductionDatabaseError("DB_SOURCE_FACT_IDENTITY_MISSING")
            facts = row.get("facts") or {}
            if table == "product_fact_versions":
                # PRIMARY product facts are one complete SKU/run snapshot, not
                # field-level rows. Preserve None versus empty string in the
                # canonical JSON so raw evidence remains faithful.
                raw_payload: dict[str, Any] = {}
                normalized_payload: dict[str, Any] = {}
                raw_available = False
                for field_name, values in facts.items():
                    if not isinstance(values, Mapping):
                        values = {"raw": values, "normalized": values}
                    raw = values.get("raw")
                    normalized = values.get("normalized")
                    raw_payload[str(field_name)] = raw
                    normalized_payload[str(field_name)] = normalized
                    raw_available = raw_available or raw is not None
                raw_json = json.dumps(raw_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                normalized_json = json.dumps(normalized_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                raw_hash = hashlib.sha256(raw_json.encode("utf-8")).hexdigest()
                normalized_hash = hashlib.sha256(normalized_json.encode("utf-8")).hexdigest()
                fact_id = hashlib.sha256(
                    f"{run_id}|{sku}|{raw_hash}|{normalized_hash}".encode("utf-8")
                ).hexdigest()
                db.execute(
                    """INSERT OR IGNORE INTO product_fact_versions
                    (fact_id,official_sku,run_id,raw_fact_json,normalized_fact_json,
                     raw_fact_hash,normalized_fact_hash,raw_fact_available,normalization_version,created_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (fact_id, sku, run_id, raw_json, normalized_json,
                     raw_hash, normalized_hash, int(raw_available), source_name, now),
                )
            else:
                for field_name, values in facts.items():
                    if not isinstance(values, Mapping):
                        values = {"raw": values, "normalized": values}
                    raw = values.get("raw")
                    normalized = values.get("normalized")
                    raw_text = "" if raw is None else str(raw)
                    normalized_text = "" if normalized is None else str(normalized)
                    raw_hash = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
                    normalized_hash = hashlib.sha256(normalized_text.encode("utf-8")).hexdigest()
                    fact_id = hashlib.sha256(
                        f"{run_id}|{sku}|{field_name}|{raw_hash}|{normalized_hash}".encode("utf-8")
                    ).hexdigest()
                    db.execute(
                        """INSERT OR IGNORE INTO source_fact_versions
                        (fact_id,run_id,official_sku,field_name,raw_value,normalized_value,
                         raw_hash,normalized_hash,source_name,observed_at,created_at)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                        (fact_id, run_id, sku, str(field_name), raw_text, normalized_text,
                         raw_hash, normalized_hash, source_name, row.get("observed_at"), now),
                    )

    @staticmethod
    def _enqueue_missing_categories(
        db: sqlite3.Connection,
        localizations: Iterable[dict[str, Any]],
        products: Iterable[dict[str, Any]],
        now: str,
    ) -> None:
        """Queue current official rows without cat2 for official-evidence repair."""
        tables = {str(row[0]) for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        if "category_backlog" not in tables or "category_backlog_events" not in tables:
            return
        urls = {
            str(row.get("sku") or row.get("official_sku") or ""): str(row.get("product_url") or "")
            for row in products
            if not row.get("_historical_minimal")
            and str(row.get("status") or "CURRENT") == "CURRENT"
        }
        for row in localizations:
            if str(row.get("language") or "").strip() != "es":
                continue
            sku = str(row.get("sku") or row.get("official_sku") or "").strip()
            cat2 = str(row.get("cat2") or "").strip()
            source_hash = str(row.get("source_hash") or "").strip()
            if not source_hash:
                source_hash = localization_source_hash({
                    "name_es": row.get("name"), "cat1_es": row.get("cat1"),
                    "cat2_es": row.get("cat2"), "spec_es": row.get("spec"),
                    "desc_es": row.get("description"), "details_es": row.get("details"),
                })
            if not sku or cat2 or not source_hash:
                continue
            # Historical evidence recovery is not a current collection gap.
            # Do not enqueue archived products for today's category repair.
            product = db.execute("SELECT status FROM products WHERE official_sku=?", (sku,)).fetchone()
            if product is None or (str(product[0]) != "CURRENT" and sku not in urls):
                continue
            queue_id = f"category-gap-{sku}-{source_hash[:16]}"
            db.execute(
                """INSERT OR IGNORE INTO category_backlog
                (queue_id,official_sku,cat1_es,cat2_es,suggested_cat2_zh,evidence_url,source_hash,status,created_at)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (queue_id, sku, row.get("cat1"), None, "", urls.get(sku, ""), source_hash, "CATEGORY_MISSING", now),
            )
            event_id = hashlib.sha256(f"{queue_id}|CATEGORY_MISSING".encode("utf-8")).hexdigest()
            db.execute(
                """INSERT OR IGNORE INTO category_backlog_events
                (event_id,queue_id,event_type,actor,evidence_json,created_at)
                VALUES(?,?,?,?,?,?)""",
                (event_id, queue_id, "CATEGORY_MISSING", "production-writer",
                 json.dumps({"source_hash": source_hash, "reason": "CAT2_EMPTY"}, ensure_ascii=False, sort_keys=True), now),
            )

    @staticmethod
    def _insert_observations(db: sqlite3.Connection, rows: Iterable[dict[str, Any]]) -> None:
        for r in rows:
            state = str(r.get("presence_state") or "UNKNOWN")
            if state not in {"PRESENT", "ABSENT", "UNKNOWN"}:
                raise ProductionDatabaseError("DB_OBSERVATION_STATE_INVALID")
            db.execute(
                """INSERT INTO observations(run_id,official_sku,observation_date,presence_state,sitemap_present,listing_present,nuevo_present,
                promotion_present,observation_complete,absence_capable,current_price,source_flag) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (r.get("run_id"), r.get("official_sku") or r.get("sku"), r.get("observation_date"), state, r.get("sitemap_present"),
                 r.get("listing_present"), r.get("nuevo_present"), r.get("promotion_present"), int(bool(r.get("observation_complete", False))),
                 int(bool(r.get("absence_capable", False))), r.get("current_price"), r.get("source_flag")),
            )

    @staticmethod
    def _upsert_lifecycle(db: sqlite3.Connection, rows: Iterable[dict[str, Any]], now: str) -> None:
        for r in rows:
            sku = str(r.get("official_sku") or r.get("sku") or "").strip()
            cid = str(r.get("canonical_id") or f"ACT{sku.zfill(7)}")
            db.execute(
                """INSERT INTO lifecycle_state(official_sku,canonical_id,first_seen_date,last_seen_date,current_status,missing_count,last_missing_date,
                offline_date,last_state_observation_date,ever_offline,last_run_id,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(official_sku) DO UPDATE SET canonical_id=excluded.canonical_id,first_seen_date=excluded.first_seen_date,
                last_seen_date=excluded.last_seen_date,current_status=excluded.current_status,missing_count=excluded.missing_count,
                last_missing_date=excluded.last_missing_date,offline_date=excluded.offline_date,last_state_observation_date=excluded.last_state_observation_date,
                ever_offline=excluded.ever_offline,last_run_id=excluded.last_run_id,updated_at=excluded.updated_at""",
                (sku, cid, r.get("first_seen_date", r.get("first_seen")), r.get("last_seen_date", r.get("last_seen")), r.get("current_status", r.get("last_status", "ACTIVE")),
                 int(r.get("missing_count", r.get("consecutive_missing", 0)) or 0), r.get("last_missing_date"), r.get("offline_date"),
                 r.get("last_state_observation_date"), int(_to_bool(r.get("ever_offline", False))), r.get("last_run_id"), now),
            )

    @staticmethod
    def _insert_prices(db: sqlite3.Connection, rows: Iterable[dict[str, Any]], run_id: str) -> None:
        for r in rows:
            key = str(r.get("event_key") or _event_key(run_id, r, "price"))
            db.execute(
                "INSERT OR IGNORE INTO price_history(canonical_id,official_sku,observed_at,old_price,new_price,change_type,run_id,event_key) VALUES(?,?,?,?,?,?,?,?)",
                (r.get("canonical_id"), r.get("official_sku") or r.get("sku"), r.get("observed_at") or r.get("date"), r.get("old_price"),
                 r.get("new_price"), r.get("change_type", r.get("direction", "CHANGE")), r.get("run_id", run_id), key),
            )

    @staticmethod
    def _insert_events(db: sqlite3.Connection, rows: Iterable[dict[str, Any]], run_id: str) -> None:
        for r in rows:
            key = str(r.get("event_key") or _event_key(run_id, r, "event"))
            db.execute(
                "INSERT OR IGNORE INTO event_history(canonical_id,official_sku,occurred_at,event_type,old_value,new_value,run_id,evidence,event_key) VALUES(?,?,?,?,?,?,?,?,?)",
                (r.get("canonical_id"), r.get("official_sku") or r.get("sku"), r.get("occurred_at") or r.get("date"), r.get("event_type"),
                 r.get("old_value"), r.get("new_value"), r.get("run_id", run_id), r.get("evidence"), key),
            )

    @staticmethod
    def _insert_reviews(db: sqlite3.Connection, rows: Iterable[dict[str, Any]], run_id: str, *, now: str) -> None:
        # Keep the dedicated V2 review table as the source of truth, while also
        # retaining the legacy sync_queue copy for older operational tooling.
        timestamp = datetime.fromisoformat(now).astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        for r in rows:
            payload = {**r, "run_id": run_id}
            review_id = str(r.get("review_id") or _event_key(run_id, r, "review"))
            entity_id = str(r.get("sku") or r.get("entity_id") or review_id)
            issue_type = str(r.get("问题类型") or r.get("issue_type") or "DATA_INCONSISTENCY")
            db.execute(
                """INSERT OR IGNORE INTO reviews(review_id,run_id,entity_id,issue_type,evidence,suggested_action,status,created_at,updated_at)
                   VALUES(?,?,?,?,?,?, 'PENDING',?,?)""",
                (review_id, run_id, entity_id, issue_type,
                 r.get("证据") or r.get("evidence"), r.get("建议动作") or r.get("suggested_action"), timestamp, timestamp),
            )
            db.execute("INSERT INTO sync_queue(entity_type,entity_id,action,status,created_at) VALUES(?,?,?, 'PENDING',?)", ("review", review_id, json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str), timestamp))

    @staticmethod
    def _validate_transaction(db: sqlite3.Connection, bundle: CommitBundle, commit_id: str) -> None:
        if db.execute("SELECT COUNT(*) FROM commit_batches WHERE commit_id=?", (commit_id,)).fetchone()[0] != 1:
            raise ProductionDatabaseError("DB_COMMIT_BATCH_MISSING")
        if db.execute("SELECT COUNT(*) FROM runs WHERE run_id=?", (bundle.run_id,)).fetchone()[0] != 1:
            raise ProductionDatabaseError("DB_RUN_MISSING")
        orphan = db.execute("SELECT COUNT(*) FROM observations o LEFT JOIN products p ON p.official_sku=o.official_sku WHERE o.run_id=? AND p.official_sku IS NULL", (bundle.run_id,)).fetchone()[0]
        if orphan:
            raise ProductionDatabaseError("DB_OBSERVATION_ORPHAN")


def _event_key(run_id: str, row: dict[str, Any], kind: str) -> str:
    payload = json.dumps({"kind": kind, "run_id": run_id, **row}, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().casefold() in {"1", "true", "yes", "y", "on", "是", "有"}


def database_status(path: Path) -> dict[str, Any]:
    """Return a compact, read-only production database status."""
    if not Path(path).exists():
        return {"exists": False, "path": str(path)}
    with connect(Path(path)) as db:
        metadata = {row[0]: row[1] for row in db.execute("SELECT key,value FROM schema_metadata")}
        try:
            latest = db.execute("SELECT commit_id,run_id,committed_at,status FROM commit_batches ORDER BY committed_at DESC LIMIT 1").fetchone()
            pending = db.execute("SELECT COUNT(*) FROM export_sync WHERE status IN ('PENDING','FAILED')").fetchone()[0]
            products = db.execute("SELECT COUNT(*) FROM products").fetchone()[0]
            lifecycle = db.execute("SELECT COUNT(*) FROM lifecycle_state").fetchone()[0]
        except sqlite3.OperationalError:
            return {"exists": True, "path": str(path), "metadata": metadata, "legacy_schema": True,
                    "latest_commit": None, "pending_export_sync": None,
                    "products": db.execute("SELECT COUNT(*) FROM products").fetchone()[0], "lifecycle": None}
        return {"exists": True, "path": str(path), "metadata": metadata, "latest_commit": dict(latest) if latest else None,
                "pending_export_sync": pending, "products": products, "lifecycle": lifecycle}


def backup_database(source: Path, destination: Path) -> dict[str, Any]:
    """Create a WAL-safe SQLite backup using the SQLite Backup API.

    A raw ``copy`` of a live WAL database can miss frames that have not yet
    been checkpointed.  The Backup API takes a consistent snapshot while the
    source remains open and is therefore the only supported production backup
    primitive.
    """
    source = Path(source)
    destination = Path(destination)
    if not source.exists():
        raise ProductionDatabaseError("DB_MISSING")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.unlink(missing_ok=True)
    src = sqlite3.connect(source)
    dst = sqlite3.connect(destination)
    try:
        src.backup(dst)
        dst.commit()
    finally:
        dst.close()
        src.close()
    check = sqlite3.connect(destination)
    try:
        integrity = check.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        check.close()
    if integrity != "ok":
        raise ProductionDatabaseError("DB_BACKUP_INTEGRITY_FAILED")
    return {"source": str(source), "destination": str(destination), "integrity": "PASS",
            "sha256": hashlib.sha256(destination.read_bytes()).hexdigest()}


_LOCALIZATION_RESTORE_FIELDS = {
    "es": {
        "cat1": "cat1_es", "cat2": "cat2_es", "spec": "spec_es",
        "description": "desc_es", "details": "details_es",
    },
    "zh": {
        "cat1": "cat1_zh", "cat2": "cat2_zh", "spec": "spec_zh",
        "description": "desc_zh", "details": "details_zh",
    },
}


def repair_primary_localization_regression(
    path: Path,
    *,
    trusted_snapshot: Path,
    run_id: str,
    staging: BatchStagingManager | None = None,
    expected_head: str | None = None,
    incident_batch_id: str | None = None,
    operator_reason: str | None = None,
    recorded_snapshot: Path | None = None,
) -> dict[str, Any]:
    """Repair a confirmed PRIMARY localization-loss incident atomically.

    Only empty localization fields are restored from a trusted prior formal
    snapshot.  Current listing facts and any detail values successfully fetched
    in the affected run are left untouched.  The affected run's derived
    ``CONTENT_CHANGE`` events are then rebuilt from the repaired records.
    """
    path = Path(path)
    trusted_snapshot = Path(trusted_snapshot)
    if recorded_snapshot is not None and staging is None:
        raise ProductionDatabaseError("MANAGED_INCIDENT_SNAPSHOT_COPY_REQUIRES_STAGING")
    source_identity = Path(recorded_snapshot) if recorded_snapshot is not None else trusted_snapshot
    if staging is not None and not (expected_head and incident_batch_id and operator_reason):
        raise ProductionDatabaseError("MANAGED_INCIDENT_APPROVAL_SCOPE_REQUIRED")
    if not path.exists():
        raise ProductionDatabaseError("DB_MISSING")
    if not trusted_snapshot.exists():
        raise ProductionDatabaseError("TRUSTED_SNAPSHOT_MISSING")
    if trusted_snapshot.name != "products_normalized.csv":
        raise ProductionDatabaseError("TRUSTED_SNAPSHOT_NOT_FORMAL")

    # A filename alone is not evidence that the CSV came from a completed
    # formal run. Require the sibling run/QA reports and bind their identity to
    # the snapshot directory before allowing any PRIMARY mutation.
    report_path = trusted_snapshot.parent / "run_report.json"
    qa_path = trusted_snapshot.parent / "qa_report.json"
    source_files = (trusted_snapshot, report_path, qa_path)
    receipts = {}
    if staging is not None:
        from ..operations.storage_foundation import sha256_file

        receipts = {input_file.name: sha256_file(input_file) for input_file in source_files}
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
        qa = json.loads(qa_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ProductionDatabaseError("TRUSTED_SNAPSHOT_EVIDENCE_MISSING") from exc
    if not isinstance(report, dict) or not isinstance(qa, dict):
        raise ProductionDatabaseError("TRUSTED_SNAPSHOT_EVIDENCE_INVALID")
    try:
        report_snapshot_matches = (
            Path(str(report.get("snapshot") or "")).resolve()
            == source_identity.parent.resolve()
        )
    except (OSError, RuntimeError):
        report_snapshot_matches = False
    report_date_matches = (
        str(report.get("run_date") or "") == source_identity.parent.parent.name
    )
    if (str(report.get("run_id") or "") != source_identity.parent.name
            or not report_snapshot_matches
            or not report_date_matches
            or str(report.get("commit_status") or "") != "FULL_COMMIT"
            or bool(report.get("dry_run"))
            or qa.get("passed") is not True
            or qa.get("state") not in {"PASS", "PASS_PRESENCE_ONLY"}):
        raise ProductionDatabaseError("TRUSTED_SNAPSHOT_NOT_FORMAL")

    with trusted_snapshot.open("r", encoding="utf-8-sig", newline="") as handle:
        snapshot_rows = {
            str(row.get("sku") or "").strip(): row
            for row in csv.DictReader(handle)
            if str(row.get("sku") or "").strip()
        }
    if not snapshot_rows:
        raise ProductionDatabaseError("TRUSTED_SNAPSHOT_EMPTY")
    if staging is not None and any(sha256_file(source_file) != receipts[source_file.name] for source_file in source_files):
        raise ProductionDatabaseError("MANAGED_INCIDENT_SNAPSHOT_CHANGED")

    from ..services.hashing import content_hash, localization_source_hash

    def present(value: Any) -> bool:
        return value is not None and str(value).strip() != ""

    restored: dict[str, int] = {"es": 0, "zh": 0}
    restored_by_field: dict[str, int] = {
        f"{language}.{field}": 0
        for language, fields in _LOCALIZATION_RESTORE_FIELDS.items()
        for field in fields
    }
    repair_commit_id = None
    with connect(path) as db:
        metadata = {row[0]: row[1] for row in db.execute("SELECT key,value FROM schema_metadata")}
        if (metadata.get("schema_family") != "ACTION_SQLITE_DATA"
                or metadata.get("schema_version") != "2.0.0"
                or metadata.get("database_role") != "PRIMARY"):
            raise ProductionDatabaseError("PRIMARY_V2_DATABASE_REQUIRED")
        affected = [str(row[0]) for row in db.execute(
            "SELECT official_sku FROM products WHERE status='CURRENT' ORDER BY official_sku"
        )]
        if not affected:
            raise ProductionDatabaseError("PRIMARY_CURRENT_EMPTY")
        missing_snapshot = sorted(set(affected) - set(snapshot_rows))
        if missing_snapshot:
            raise ProductionDatabaseError("TRUSTED_SNAPSHOT_SKU_MISMATCH")
        commit_row = db.execute(
            "SELECT commit_id,event_count FROM commit_batches WHERE run_id=?", (run_id,)
        ).fetchone()
        if commit_row is None:
            raise ProductionDatabaseError("AFFECTED_RUN_COMMIT_MISSING")
        event_count_before = int(commit_row[1] or 0)

        try:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM schema_metadata WHERE key='storage_ledger_baseline'").fetchone() and staging is None:
                raise ProductionDatabaseError("MANAGED_PRIMARY_REPAIR_REQUIRES_DEDICATED_RECOVERY")
            require_managed_staging(db, staging)
            batch = None
            if staging is not None:
                head = db.execute("SELECT commit_id FROM commit_batches WHERE status='COMMITTED' "
                                  "ORDER BY committed_at DESC,commit_id DESC LIMIT 1").fetchone()
                if head is None or head[0] != expected_head or commit_row[0] != expected_head:
                    raise ProductionDatabaseError("MANAGED_INCIDENT_HEAD_MISMATCH")
                batch = staging.stage(
                    batch_id=incident_batch_id, source_type="LOCALIZATION_REGRESSION_REPAIR",
                    base_commit_id=expected_head,
                    payload={"run_id": run_id, "trusted_snapshot": str(source_identity),
                             "operator_reason": operator_reason, "incident_batch_id": incident_batch_id},
                    qa_evidence={"state": "PASS", "trusted_run": report, "trusted_qa": qa},
                    source_manifest={"files": receipts},
                    attachments={receipts[input_file.name]: input_file for input_file in source_files},
                )
            for sku in affected:
                source = snapshot_rows[sku]
                for language, fields in _LOCALIZATION_RESTORE_FIELDS.items():
                    row = db.execute(
                        "SELECT name,cat1,cat2,spec,description,details FROM product_localizations "
                        "WHERE official_sku=? AND language=?", (sku, language)
                    ).fetchone()
                    if row is None:
                        raise ProductionDatabaseError("PRIMARY_LOCALIZATION_ROW_MISSING")
                    values = dict(row)
                    changes: dict[str, Any] = {}
                    for column, source_field in fields.items():
                        candidate = source.get(source_field)
                        if not present(values.get(column)) and present(candidate):
                            changes[column] = candidate
                            restored[language] += 1
                            restored_by_field[f"{language}.{column}"] += 1
                    if changes:
                        assignments = ", ".join(f"{column}=?" for column in changes)
                        db.execute(
                            f"UPDATE product_localizations SET {assignments}, updated_at=CURRENT_TIMESTAMP "
                            "WHERE official_sku=? AND language=?",
                            (*changes.values(), sku, language),
                        )

            # The source hash is a contract over the ES fact fields, so it must
            # be recomputed after a field-level recovery.  Both language rows
            # share that ES fact hash.
            es_rows = db.execute(
                "SELECT p.official_sku,es.name,es.cat1,es.cat2,es.spec,es.description,es.details "
                "FROM products p JOIN product_localizations es "
                "ON es.official_sku=p.official_sku AND es.language='es' WHERE p.status='CURRENT'"
            ).fetchall()
            for row in es_rows:
                fact = {
                    "name_es": row[1], "cat1_es": row[2], "cat2_es": row[3], "spec_es": row[4],
                    "desc_es": row[5], "details_es": row[6],
                }
                db.execute(
                    "UPDATE product_localizations SET source_hash=? WHERE official_sku=? AND language IN ('es','zh')",
                    (localization_source_hash(fact), row[0]),
                )

            # Rebuild only the derived content events for the affected run;
            # price and badge events were computed from independent Listing
            # evidence and are deliberately preserved.
            deleted_events = db.execute(
                "DELETE FROM event_history WHERE run_id=? AND event_type='CONTENT_CHANGE'", (run_id,)
            ).rowcount
            current_rows = db.execute(
                """SELECT p.canonical_id,p.official_sku,p.name_es,p.product_url,p.image_url,
                   es.name,es.cat1,es.cat2,es.spec,es.description,es.details
                   FROM products p JOIN product_localizations es
                   ON es.official_sku=p.official_sku AND es.language='es'
                   WHERE p.status='CURRENT' ORDER BY p.official_sku"""
            ).fetchall()
            rebuilt_events = 0
            for row in current_rows:
                sku = str(row[1])
                before = _snapshot_fact_record(snapshot_rows[sku])
                after = {
                    "name_es": row[5] or row[2], "cat1_es": row[6], "cat2_es": row[7],
                    "spec_es": row[8], "desc_es": row[9], "details_es": row[10],
                    "product_url": row[3], "image_url": row[4],
                }
                if content_hash(before) == content_hash(after):
                    continue
                event = {
                    "canonical_id": row[0], "sku": sku, "date": _run_date(run_id),
                    "event_type": "CONTENT_CHANGE", "old_value": content_hash(before)[:12],
                    "new_value": content_hash(after)[:12], "evidence": run_id, "run_id": run_id,
                }
                key = _event_key(run_id, event, "event")
                db.execute(
                    "INSERT INTO event_history(canonical_id,official_sku,occurred_at,event_type,old_value,new_value,run_id,evidence,event_key) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (event["canonical_id"], sku, event["date"], event["event_type"], event["old_value"],
                     event["new_value"], run_id, event["evidence"], key),
                )
                rebuilt_events += 1

            event_count_after = db.execute(
                "SELECT COUNT(*) FROM event_history WHERE run_id=?", (run_id,)
            ).fetchone()[0]
            db.execute(
                "UPDATE commit_batches SET event_count=? WHERE commit_id=?",
                (event_count_after, commit_row[0]),
            )

            evidence = json.dumps({
                "run_id": run_id, "trusted_snapshot": str(source_identity), "current_sku_count": len(affected),
                "restored": restored, "restored_by_field": restored_by_field,
                "content_events_deleted": deleted_events, "content_events_rebuilt": rebuilt_events,
                "commit_event_count_before": event_count_before, "commit_event_count_after": event_count_after,
            }, ensure_ascii=False, sort_keys=True)
            db.execute(
                "INSERT INTO migration_source_issues(source_name,issue_type,entity_id,details) VALUES(?,?,?,?)",
                ("sqlite_primary_recovery", "LOCALIZATION_REGRESSION_REPAIRED", run_id, evidence),
            )
            if batch is None:
                db.commit()
            else:
                approved_at = batch.created_at_utc
                repair_commit_id = f"{approved_at[:10]}_{incident_batch_id}_{batch.payload_hash[:12]}"
                db.execute(
                    "INSERT INTO runs(run_id,run_date,status,qa_state,dry_run,started_at,ended_at,schema_version) "
                    "VALUES(?,?,'COMMITTED','PASS',0,?,?,'2.0.0')",
                    (incident_batch_id, approved_at[:10], approved_at, approved_at),
                )
                db.execute(
                    "INSERT INTO run_evidence(run_id,snapshot_path,snapshot_hash,evidence_json) VALUES(?,?,?,?)",
                    (incident_batch_id, str(source_identity), receipts[trusted_snapshot.name], evidence),
                )
                db.execute(
                    "INSERT INTO commit_batches(commit_id,run_id,base_commit_id,bundle_hash,schema_version,"
                    "started_at,committed_at,product_count,observation_count,price_event_count,event_count,status) "
                    "VALUES(?,?,?,?,'2.0.0',?,?,?,0,0,0,'COMMITTED')",
                    (repair_commit_id, incident_batch_id, expected_head, batch.payload_hash,
                     approved_at, approved_at, len(affected)),
                )
                db.execute("INSERT INTO export_sync(commit_id,status) VALUES(?, 'PENDING')", (repair_commit_id,))
                supersede_older_export_sync(db, repair_commit_id)
                commit_staged_transaction(db, batch, repair_commit_id)
        except Exception:
            db.rollback()
            raise
    return {
        "status": "REPAIRED", "run_id": run_id, "trusted_snapshot": str(source_identity),
        **({"commit_id": repair_commit_id, "base_commit_id": expected_head} if repair_commit_id else {}),
        "current_sku_count": len(affected), "restored": restored, "restored_by_field": restored_by_field,
        "content_events_deleted": deleted_events, "content_events_rebuilt": rebuilt_events,
        "commit_event_count_before": event_count_before, "commit_event_count_after": event_count_after,
    }


def _snapshot_fact_record(row: Mapping[str, Any]) -> dict[str, Any]:
    """Map a normalized snapshot CSV row to the content-hash fact contract."""
    return {
        key: (row.get(key) or None)
        for key in ("name_es", "cat1_es", "cat2_es", "spec_es", "desc_es", "details_es", "product_url", "image_url")
    }


def _run_date(run_id: str) -> str:
    value = str(run_id).split("_", 1)[0]
    try:
        datetime.fromisoformat(value)
    except ValueError as exc:
        raise ProductionDatabaseError("RUN_ID_DATE_INVALID") from exc
    return value


def promote_database_role(path: Path, *, target_role: str = "PRIMARY") -> dict[str, str]:
    """Explicitly promote a validated V2 database; never called implicitly."""
    if target_role != "PRIMARY":
        raise ProductionDatabaseError("DB_ROLE_TARGET_UNSUPPORTED")
    if not Path(path).exists():
        raise ProductionDatabaseError("DB_MISSING")
    with connect(Path(path)) as db:
        metadata = {row[0]: row[1] for row in db.execute("SELECT key,value FROM schema_metadata")}
        if metadata.get("schema_family") != "ACTION_SQLITE_DATA" or metadata.get("schema_version") != "2.0.0":
            raise ProductionDatabaseError("DB_V2_SCHEMA_REQUIRED")
        current = metadata.get("database_role")
        if current == "PRIMARY":
            return {"previous_role": "PRIMARY", "role": "PRIMARY", "status": "ALREADY_PRIMARY"}
        if current != "SHADOW":
            raise ProductionDatabaseError("DB_ROLE_INVALID")
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchall():
            raise ProductionDatabaseError("DB_NOT_SAFE_TO_PROMOTE")
        db.execute("UPDATE schema_metadata SET value='PRIMARY' WHERE key='database_role'")
    return {"previous_role": "SHADOW", "role": "PRIMARY", "status": "PROMOTED"}


_DETAIL_CORRECTION_FIELDS = {
    "name_es": ("products", "name_es"),
    "cat1_es": ("product_localizations", "cat1"),
    "cat2_es": ("product_localizations", "cat2"),
    "spec_es": ("product_localizations", "spec"),
    "desc_es": ("product_localizations", "description"),
    "details_es": ("product_localizations", "details"),
    "product_url": ("products", "product_url"),
    "image_url": ("products", "image_url"),
}


def apply_detail_corrections(
    path: Path,
    *,
    parent_run_id: str,
    details_by_sku: Mapping[str, Mapping[str, Any]],
    mode: str,
    source_run_date: str | None = None,
    detail_verified_at: Mapping[str, str] | None = None,
    staging: BatchStagingManager | None = None,
) -> dict[str, Any]:
    """Apply validated Detail facts directly to a SQLite PRIMARY database.

    Detail is an enrichment source only.  This function intentionally has no
    SQL path for prices, presence, status or lifecycle columns, and records
    every field change before rebuilding the derived content-change evidence.
    """
    if mode not in {"APPLY", "BACKFILL"}:
        raise ProductionDatabaseError("DETAIL_CORRECTION_MODE_INVALID")
    verified = dict(detail_verified_at or {})
    if verified and mode != "APPLY":
        raise ProductionDatabaseError("DETAIL_SUCCESS_REQUIRES_FORMAL_APPLY")
    for sku, stamp in verified.items():
        if sku not in details_by_sku or not {"desc_es", "details_es"}.issubset(details_by_sku[sku]):
            raise ProductionDatabaseError("DETAIL_SUCCESS_FIELDS_NOT_VERIFIED")
        datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    path = Path(path)
    migrate_v2(path, role="PRIMARY")
    from ..services.hashing import content_hash, localization_source_hash

    changed_skus: set[str] = set()
    changed_fields = 0
    content_events = 0
    with connect(path) as db:
        metadata = {row[0]: row[1] for row in db.execute("SELECT key,value FROM schema_metadata")}
        if metadata.get("database_role") != "PRIMARY":
            raise ProductionDatabaseError("DETAIL_CORRECTION_REQUIRES_SQLITE_PRIMARY")
        parent = db.execute(
            "SELECT c.commit_id,r.run_date,r.qa_state,r.dry_run FROM commit_batches c JOIN runs r ON r.run_id=c.run_id WHERE c.run_id=? AND c.status='COMMITTED'",
            (parent_run_id,),
        ).fetchone()
        if mode == "APPLY" and (parent is None or str(parent[2]) not in {"PASS", "PASS_PRESENCE_ONLY"} or bool(parent[3])):
            raise ProductionDatabaseError("DETAIL_CORRECTION_PARENT_NOT_FORMAL")
        event_date = str(parent[1]) if parent is not None else str(source_run_date or "")
        if not event_date:
            raise ProductionDatabaseError("DETAIL_CORRECTION_SOURCE_DATE_MISSING")
        head = db.execute("SELECT commit_id FROM commit_batches WHERE status='COMMITTED' ORDER BY committed_at DESC,commit_id DESC LIMIT 1").fetchone()
        if head is None:
            raise ProductionDatabaseError("DETAIL_CORRECTION_HEAD_MISSING")
        baseline_head_id = str(head[0])
        if mode == "APPLY" and str(parent[0]) != baseline_head_id:
            raise ProductionDatabaseError("DETAIL_CORRECTION_PARENT_NOT_CURRENT_HEAD")
        try:
            db.execute("BEGIN IMMEDIATE")
            require_managed_staging(db, staging)
            locked_head = db.execute(
                "SELECT commit_id FROM commit_batches WHERE status='COMMITTED' ORDER BY committed_at DESC,commit_id DESC LIMIT 1"
            ).fetchone()
            if locked_head is None or str(locked_head[0]) != baseline_head_id:
                raise ProductionDatabaseError("BASELINE_CHANGED_BEFORE_DETAIL_CORRECTION")
            if mode == "APPLY":
                locked_parent = db.execute(
                    "SELECT commit_id FROM commit_batches WHERE run_id=? AND status='COMMITTED'", (parent_run_id,)
                ).fetchone()
                if locked_parent is None or str(locked_parent[0]) != baseline_head_id:
                    raise ProductionDatabaseError("DETAIL_CORRECTION_PARENT_NOT_CURRENT_HEAD")

            pending: list[dict[str, Any]] = []
            unchanged_verified_sources: dict[str, dict[str, Any]] = {}
            for sku in sorted(details_by_sku):
                sku = str(sku).strip()
                detail = details_by_sku[sku]
                row = db.execute(
                    """SELECT p.canonical_id,p.status,p.name_es,p.product_url,p.image_url,
                              es.name,es.cat1,es.cat2,es.spec,es.description,es.details
                       FROM products p JOIN product_localizations es
                       ON es.official_sku=p.official_sku AND es.language='es'
                       WHERE p.official_sku=?""",
                    (sku,),
                ).fetchone()
                if row is None:
                    raise ProductionDatabaseError(f"DETAIL_CORRECTION_SKU_MISSING:{sku}")
                if str(row[1]) != "CURRENT":
                    raise ProductionDatabaseError(f"DETAIL_CORRECTION_SKU_NOT_CURRENT:{sku}")
                before = {
                    "name_es": row[5] or row[2], "cat1_es": row[6], "cat2_es": row[7],
                    "spec_es": row[8], "desc_es": row[9], "details_es": row[10],
                    "product_url": row[3], "image_url": row[4],
                }
                changes: list[tuple[str, str, Any, Any]] = []
                for field, (table, column) in _DETAIL_CORRECTION_FIELDS.items():
                    value = detail.get(field)
                    if value is None or str(value).strip() == "":
                        continue
                    old = before.get(field)
                    if mode == "BACKFILL" and old is not None and str(old).strip() != "":
                        continue
                    if str(old or "") == str(value):
                        continue
                    changes.append((field, table, old, value))
                if not changes:
                    if sku in verified:
                        unchanged_verified_sources[sku] = before
                    continue
                after = dict(before)
                after.update({field: value for field, _table, _old, value in changes})
                pending.append({"sku": sku, "row": row, "before": before, "after": after, "changes": changes})

            # A correction that changes facts is itself an immutable formal
            # version.  The parent remains untouched; all derived records and
            # CONTENT_CHANGE events are owned by this correction run.
            # Replaying the same capture evidence must not create another
            # metadata commit. New facts or a genuinely new capture still do.
            for sku, source in unchanged_verified_sources.items():
                state = db.execute(
                    "SELECT detail_last_success_at,detail_source_hash,detail_status "
                    "FROM product_detail_state WHERE official_sku=?", (sku,),
                ).fetchone()
                if state and tuple(state) == (verified[sku], localization_source_hash(source), "COMPLETE"):
                    verified.pop(sku)
            if not pending and not verified:
                db.rollback()
                return {"status": "NOOP", "mode": mode, "parent_run_id": parent_run_id,
                        "base_commit_id": baseline_head_id, "commit_id": baseline_head_id,
                        "correction_run_id": None, "applied_skus": 0, "applied_fields": 0,
                        "content_change_events": 0}
            correction_run_id = (
                f"detail_{mode.lower()}_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}_"
                f"{uuid.uuid4().hex[:8]}"
            )
            started_at = datetime.now(timezone.utc).isoformat()
            payload = {
                "operation": "DETAIL_CORRECTION", "mode": mode,
                "parent_run_id": parent_run_id, "parent_commit_id": str(parent[0]) if parent else None,
                "base_commit_id": baseline_head_id,
                "affected_skus": len(pending),
                "affected_fields": sum(len(item["changes"]) for item in pending),
                "detail_verified_at": verified,
            }
            bundle_hash = hashlib.sha256(
                json.dumps({**payload, "details": details_by_sku}, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()
            batch = None
            if staging is not None:
                batch_id = f"detail-{bundle_hash}"
                batch = staging.stage(
                    batch_id=batch_id, source_type="DETAIL_CORRECTION", base_commit_id=baseline_head_id,
                    payload={"parent_run_id": parent_run_id, "details_by_sku": details_by_sku,
                             "mode": mode, "source_run_date": source_run_date,
                             "detail_verified_at": dict(detail_verified_at or {}), "recovery_format": 2},
                    qa_evidence={"state": "PASS", "affected_fields": payload["affected_fields"]},
                    source_manifest={"parent_run_id": parent_run_id, "capture_hash": bundle_hash},
                )
                correction_run_id = f"detail_{mode.lower()}_{bundle_hash[:24]}"
                started_at = batch.created_at_utc
            correction_commit_id = f"{event_date}_{correction_run_id}_{bundle_hash[:12]}"
            db.execute(
                "INSERT INTO runs(run_id,run_date,status,qa_state,dry_run,started_at,ended_at,schema_version) VALUES(?,?,?,?,?,?,?,?)",
                (correction_run_id, event_date, "COMMITTED", "PASS", 0, started_at, started_at, "2.0.0"),
            )
            db.execute(
                "INSERT INTO run_evidence(run_id,snapshot_path,snapshot_hash,evidence_json) VALUES(?,?,?,?)",
                (correction_run_id, None, None, json.dumps(payload, ensure_ascii=False, sort_keys=True)),
            )
            db.execute(
                "INSERT INTO commit_batches(commit_id,run_id,base_commit_id,bundle_hash,schema_version,started_at,committed_at,product_count,observation_count,price_event_count,event_count,status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (correction_commit_id, correction_run_id, baseline_head_id, bundle_hash, "2.0.0", started_at, started_at,
                 len(pending), 0, 0, 0, "COMMITTED"),
            )
            db.execute("INSERT INTO export_sync(commit_id,status) VALUES(?, 'PENDING')", (correction_commit_id,))
            supersede_older_export_sync(db, correction_commit_id)
            stable_time = datetime.fromisoformat(started_at).astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')

            for item in pending:
                sku = item["sku"]
                row = item["row"]
                before = item["before"]
                after = item["after"]
                changes = item["changes"]
                for field, table, old, value in changes:
                    if table == "products":
                        db.execute(f"UPDATE products SET {_DETAIL_CORRECTION_FIELDS[field][1]}=?,updated_at=? WHERE official_sku=?", (value, stable_time, sku))
                        if field == "name_es":
                            # The product convenience column and the ES
                            # localization are one official fact and must not
                            # diverge after a Detail correction.
                            db.execute("UPDATE product_localizations SET name=?,updated_at=?,last_commit_id=?,applied_commit_id=? WHERE official_sku=? AND language='es'", (value, stable_time, correction_commit_id, correction_commit_id, sku))
                    else:
                        db.execute(f"UPDATE product_localizations SET {_DETAIL_CORRECTION_FIELDS[field][1]}=?,updated_at=?,last_commit_id=?,applied_commit_id=? WHERE official_sku=? AND language='es'", (value, stable_time, correction_commit_id, correction_commit_id, sku))
                fact_hash = localization_source_hash(after)
                db.execute("UPDATE products SET source_hash=?,updated_at=? WHERE official_sku=?", (fact_hash, stable_time, sku))
                db.execute("UPDATE product_localizations SET source_hash=?,last_commit_id=?,applied_commit_id=?,freshness_status='CURRENT',updated_at=? WHERE official_sku=? AND language='es'", (fact_hash, correction_commit_id, correction_commit_id, stable_time, sku))
                text_changed = any(field in {"name_es", "cat1_es", "cat2_es", "spec_es", "desc_es", "details_es"} for field, _table, _old, _value in changes)
                if text_changed:
                    # Chinese content was not regenerated by this operation;
                    # retain its old provenance and explicitly mark it stale.
                    db.execute("UPDATE product_localizations SET freshness_status='STALE',updated_at=? WHERE official_sku=? AND language='zh'", (stable_time, sku))
                for field, _table, old, value in changes:
                    db.execute(
                        "INSERT INTO detail_corrections(correction_id,parent_run_id,official_sku,field_name,old_value,new_value,mode,source_hash,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                        ((uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(["action-detail-v2", batch.batch_id, sku, field], ensure_ascii=False)).hex if batch else uuid.uuid4().hex), parent_run_id, sku, field, None if old is None else str(old), str(value), mode, fact_hash, stable_time),
                    )
                if content_hash(before) != content_hash(after):
                    event = {
                        "canonical_id": row[0], "sku": sku, "date": event_date, "event_type": "CONTENT_CHANGE",
                        "old_value": content_hash(before)[:12], "new_value": content_hash(after)[:12], "evidence": f"DETAIL_{mode}", "run_id": correction_run_id,
                    }
                    key = _event_key(correction_run_id, event, "detail-correction")
                    db.execute("DELETE FROM event_history WHERE event_key=?", (key,))
                    db.execute(
                        "INSERT INTO event_history(canonical_id,official_sku,occurred_at,event_type,old_value,new_value,run_id,evidence,event_key) VALUES(?,?,?,?,?,?,?,?,?)",
                        (event["canonical_id"], sku, event["date"], event["event_type"], event["old_value"], event["new_value"], correction_run_id, event["evidence"], key),
                    )
                    content_events += 1
                changed_skus.add(sku)
                changed_fields += len(changes)
            verified_rows = []
            for sku, stamp in verified.items():
                row = db.execute("SELECT name,cat1,cat2,spec,description,details FROM product_localizations WHERE official_sku=? AND language='es'", (sku,)).fetchone()
                verified_rows.append({"sku": sku, **dict(zip(("name_es", "cat1_es", "cat2_es", "spec_es", "desc_es", "details_es"), row)),
                                      "detail_fields_source": "DETAIL_CURRENT_RUN", "detail_status": "COMPLETE", "detail_last_success_at": stamp})
            ProductionWriter._record_detail_success(db, verified_rows, correction_run_id, now=started_at)
            db.execute("UPDATE commit_batches SET event_count=? WHERE commit_id=?", (content_events, correction_commit_id))
            commit_staged_transaction(db, batch, correction_commit_id)
        except Exception:
            db.rollback()
            raise
    return {"status": "SUCCESS", "parent_run_id": parent_run_id,
            "source_parent_run_id": parent_run_id,
            "source_parent_commit_id": str(parent[0]) if parent else None,
            "base_commit_id": baseline_head_id, "correction_run_id": correction_run_id,
            "commit_id": correction_commit_id,
            "applied_skus": len(changed_skus), "applied_fields": changed_fields,
            "content_change_events": content_events, "mode": mode}


def apply_localization_correction(
    path: Path,
    *,
    run_id: str,
    localizations_by_sku: Mapping[str, Mapping[str, Any]],
    source_hashes: Mapping[str, str],
    apply_date: str | None = None,
) -> dict[str, Any]:
    """Prepare immutable zh-only patches without approving or applying them.

    This legacy compatibility entry point is intentionally PREPARE-only.  It
    creates ``PATCH_CREATED`` rows and returns their ids; a separate reviewer
    must append ``PATCH_APPROVED`` and a separate apply coordinator must call
    :func:`apply_approved_localization_patches`.  A caller cannot turn an
    arbitrary candidate into an approved production write by using this API.
    """
    path = Path(path); migrate_v2(path, role="PRIMARY")
    expected_base_commit_id = None
    with connect(path) as db:
        row = db.execute("SELECT commit_id FROM commit_batches WHERE status='COMMITTED' ORDER BY committed_at DESC,commit_id DESC LIMIT 1").fetchone()
        expected_base_commit_id = str(row[0]) if row else None
    if not expected_base_commit_id:
        raise ProductionDatabaseError("LOCALIZATION_CORRECTION_HEAD_MISSING")
    from .immutable_patches import create_localization_patch
    from ..services.hashing import localization_field_source_hash, localization_source_hash
    patch_ids: list[str] = []
    for sku, values in sorted(localizations_by_sku.items()):
        sku = str(sku).strip()
        with connect(path) as db:
            current = db.execute("SELECT name,cat1,cat2,spec,description,details FROM product_localizations WHERE official_sku=? AND language='zh'", (sku,)).fetchone()
        current_values = dict(zip(("name", "cat1", "cat2", "spec", "description", "details"), current or (None,) * 6))
        # Unit price is a deterministic display field, not an AI localization
        # patch and is intentionally left to the existing formatter path.
        for field, value in values.items():
            if field == "unit_price":
                continue
            if field not in {"name", "cat1", "cat2", "spec", "description", "details"} or value is None:
                continue
            patch_id = f"legacy_{run_id}_{sku}_{field}_{uuid.uuid4().hex[:10]}"
            source_hash_value = str(source_hashes.get(sku) or "")
            create_localization_patch(
                path, patch_id=patch_id, official_sku=sku, language="zh", field_name=field,
                old_value=current_values.get(field), new_value=str(value), source_hash=source_hash_value,
                source_allowlist=(str(values.get(f"{field}_source") or "LOCALIZATION"),),
                created_by="LOCALIZATION", evidence={"field_name": field, "base_commit_id": expected_base_commit_id},
            )
            patch_ids.append(patch_id)
            current_values[field] = str(value)
    if not patch_ids:
        return {"status": "NOOP", "base_commit_id": expected_base_commit_id, "patch_ids": [], "prepared_fields": 0}
    return {
        "status": "PATCHES_CREATED", "base_commit_id": expected_base_commit_id,
        "patch_ids": patch_ids, "prepared_fields": len(patch_ids),
        "unit_prices_pending": {
            sku: values.get("unit_price") for sku, values in localizations_by_sku.items()
            if values.get("unit_price") is not None
        },
    }


def apply_approved_localization_patches(
    path: Path,
    *,
    patch_ids: Iterable[str],
    expected_base_commit_id: str,
    actor: str = "system",
    run_id: str | None = None,
    unit_prices: Mapping[str, Any] | None = None,
    delegated_approval: Mapping[str, Any] | None = None,
    staging: BatchStagingManager | None = None,
    delegated_evidence_copies: Mapping[str, Path] | None = None,
) -> dict[str, Any]:
    """Apply only approved immutable patches in one SQLite transaction.

    The gate binds the patch bundle to the committed HEAD and verifies each
    old value and Spanish source hash before changing a single field.  No
    aggregate status is fanned out to unrelated fields.
    """
    if not expected_base_commit_id:
        raise ProductionDatabaseError("LOCALIZATION_APPLY_BASE_COMMIT_REQUIRED")
    if delegated_evidence_copies is not None and (staging is None or delegated_approval is None):
        raise ProductionDatabaseError("RECOVERY_DELEGATED_EVIDENCE_REQUIRES_MANAGED_APPLY")
    if delegated_approval is not None and unit_prices:
        raise ProductionDatabaseError("DELEGATION_UNIT_PRICES_NOT_ALLOWED")
    path = Path(path); migrate_v2(path, role="PRIMARY")
    from .immutable_patches import ImmutablePatchError, _append_event, _columns, _validate_patch_apply_in_connection
    from ..services.hashing import localization_field_source_hash, localization_source_hash
    ids = list(dict.fromkeys(str(value).strip() for value in patch_ids if str(value).strip()))
    if not ids:
        raise ProductionDatabaseError("LOCALIZATION_APPLY_PATCHES_REQUIRED")
    now = datetime.now(timezone.utc).isoformat(); run_id = run_id or f"localization_apply_{uuid.uuid4().hex[:12]}"
    with connect(path) as db:
        role = db.execute("SELECT value FROM schema_metadata WHERE key='database_role'").fetchone()
        if not role or str(role[0]) != "PRIMARY":
            raise ProductionDatabaseError("LOCALIZATION_CORRECTION_REQUIRES_SQLITE_PRIMARY")
        try:
            db.execute("BEGIN IMMEDIATE")
            require_managed_staging(db, staging)
            head = db.execute("SELECT commit_id FROM commit_batches WHERE status='COMMITTED' ORDER BY committed_at DESC,commit_id DESC LIMIT 1").fetchone()
            if not head or str(head[0]) != str(expected_base_commit_id):
                raise ProductionDatabaseError("STALE_LOCALIZATION_APPLY_BUNDLE")
            patch_columns = _columns(db, "localization_patches")
            event_columns = _columns(db, "localization_patch_events")
            event_time = "occurred_at" if "occurred_at" in event_columns else "created_at"
            event_payload = "event_json" if "event_json" in event_columns else "evidence_json"
            patch_rows = []
            delegated_revisions = []
            delegated_attachments = {}
            for patch_id in ids:
                row = db.execute("SELECT * FROM localization_patches WHERE patch_id=?", (patch_id,)).fetchone()
                if row is None:
                    raise ProductionDatabaseError("PATCH_NOT_FOUND:" + patch_id)
                patch_columns = [str(item[1]) for item in db.execute("PRAGMA table_info(localization_patches)").fetchall()]
                patch = dict(zip(patch_columns, row))
                es = db.execute("SELECT name,cat1,cat2,spec,description,details FROM product_localizations WHERE official_sku=? AND language='es'", (patch["official_sku"],)).fetchone()
                if es is None: raise ProductionDatabaseError("PATCH_SOURCE_ROW_MISSING:" + patch["official_sku"])
                source_hash = localization_source_hash({"name_es": es[0], "cat1_es": es[1], "cat2_es": es[2], "spec_es": es[3], "desc_es": es[4], "details_es": es[5]})
                current = db.execute(f"SELECT {patch['field_name']} FROM product_localizations WHERE official_sku=? AND language='zh'", (patch["official_sku"],)).fetchone()
                current_value = "" if current is None or current[0] is None else str(current[0])
                source_name = ""
                # The shared validator reads the approval event and enforces
                # the patch's source allowlist (or the explicit legacy policy).
                approval_probe = db.execute(
                    f"SELECT {event_payload} FROM localization_patch_events WHERE patch_id=? "
                    "ORDER BY rowid DESC LIMIT 1", (patch_id,)
                ).fetchone()
                if approval_probe:
                    try:
                        source_name = str((json.loads(approval_probe[0] or "{}")).get("source_name") or "")
                    except json.JSONDecodeError:
                        source_name = ""
                try:
                    service_actors = ()
                    if delegated_approval is not None:
                        from ..localization.delegated_approval import validate_delegation, validate_delegated_revision
                        delegated_actor = str(delegated_approval.get("actor") or "")
                        delegation_digest = validate_delegation(delegated_approval, delegated_actor)
                        approval_record = json.loads(approval_probe[0] or "{}") if approval_probe else {}
                        if approval_record.get("delegation_hash") != delegation_digest:
                            raise ProductionDatabaseError("DELEGATION_PATCH_BINDING_MISMATCH")
                        revision_id = str(approval_record.get("revision_id") or "")
                        review = validate_delegated_revision(
                            db, delegated_approval, actor=delegated_actor, revision_id=revision_id,
                            evidence_copies=delegated_evidence_copies,
                        )
                        delegated_revisions.append(revision_id)
                        review_evidence = delegated_approval["reviews"][revision_id]
                        digest = review_evidence["evidence_sha256"]
                        delegated_attachments[digest] = (
                            (delegated_evidence_copies or {}).get(digest) or Path(review_evidence["evidence_ref"])
                        )
                        if (review["sku"] != patch["official_sku"] or review["field"] != patch["field_name"]
                                or review["source_hash"] != source_hash):
                            raise ProductionDatabaseError("DELEGATION_PATCH_SCOPE_MISMATCH")
                        from ..localization.hashes import value_hash
                        if value_hash(str(patch.get("new_value") or "")) != review["target_hash"]:
                            raise ProductionDatabaseError("DELEGATION_PATCH_TARGET_MISMATCH")
                        service_actors = (delegated_actor,)
                    validated = _validate_patch_apply_in_connection(
                        db, patch_id=patch_id, current_source_hash=source_hash,
                        source_name=source_name, current_value=current_value,
                        expected_base_commit_id=expected_base_commit_id,
                        authorized_service_actors=service_actors,
                    )
                except ImmutablePatchError as exc:
                    raise ProductionDatabaseError(str(exc) + ":" + patch_id) from exc
                patch_rows.append((patch, validated["approval_evidence"], validated["approval_actor"], validated["approval_at"], source_hash))
            bundle_hash = hashlib.sha256(json.dumps({"base_commit_id": expected_base_commit_id, "patch_ids": ids}, sort_keys=True).encode()).hexdigest()
            batch = None
            if staging is not None:
                delegated_recovery = {}
                if delegated_revisions:
                    delegated_recovery = {
                        "delegated_registry": capture_delegated_registry(db, delegated_revisions),
                        "delegated_evidence_hashes": sorted(delegated_attachments),
                    }
                batch = staging.stage(
                    batch_id=run_id, source_type="LOCALIZATION_PATCH_APPLY",
                    base_commit_id=expected_base_commit_id,
                    payload={"patch_ids": ids, "actor": actor, "run_id": run_id,
                             "unit_prices": dict(unit_prices or {}), "delegated_approval": delegated_approval},
                    qa_evidence={"state": "PASS", **delegated_recovery, "approved_patches": [
                        {"patch": patch, "approval": approval, "actor": approver, "approved_at": approved_at,
                         "events": [dict(row) for row in db.execute(
                             "SELECT * FROM localization_patch_events WHERE patch_id=? ORDER BY rowid",
                             (patch["patch_id"],),
                         )]}
                        for patch, approval, approver, approved_at, _ in patch_rows
                    ]},
                    source_manifest={"source_hashes": {patch["patch_id"]: source_hash
                                                      for patch, _, _, _, source_hash in patch_rows}},
                    attachments=delegated_attachments,
                )
                now = batch.created_at_utc
            commit_id = f"{now[:10]}_{run_id}_{bundle_hash[:12]}"
            db.execute("INSERT INTO runs(run_id,run_date,status,qa_state,dry_run,started_at,ended_at,schema_version) VALUES(?,?,?,?,?,?,?,?)", (run_id, now[:10], "COMMITTED", "PASS", 0, now, now, "2.0.0"))
            db.execute("INSERT INTO run_evidence(run_id,snapshot_path,snapshot_hash,evidence_json) VALUES(?,?,?,?)", (run_id, None, None, json.dumps({"operation": "LOCALIZATION_PATCH_APPLY", "patch_ids": ids, "base_commit_id": expected_base_commit_id}, sort_keys=True)))
            db.execute("INSERT INTO commit_batches(commit_id,run_id,base_commit_id,bundle_hash,schema_version,started_at,committed_at,product_count,observation_count,price_event_count,event_count,status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (commit_id, run_id, expected_base_commit_id, bundle_hash, "2.0.0", now, now, len({r[0]["official_sku"] for r in patch_rows}), 0, 0, len(patch_rows), "COMMITTED"))
            db.execute("INSERT INTO export_sync(commit_id,status) VALUES(?, 'PENDING')", (commit_id,))
            supersede_older_export_sync(db, commit_id)
            from .provenance import sync_localization_field_provenance
            for patch, approval, approval_actor, approval_at, source_hash in patch_rows:
                sku = patch["official_sku"]; field = patch["field_name"]; new_value = patch.get("new_value")
                # ``es`` from the validation loop belongs to its last patch.
                # Re-read this patch's official source before deriving the
                # field-level provenance hash; a multi-SKU batch must never
                # bind one SKU's Chinese field to another SKU's source facts.
                es = db.execute(
                    "SELECT name,cat1,cat2,spec,description,details FROM product_localizations WHERE official_sku=? AND language='es'",
                    (sku,),
                ).fetchone()
                if es is None:
                    raise ProductionDatabaseError("PATCH_SOURCE_ROW_MISSING:" + sku)
                patch_source = str(approval.get("source_name") or "PATCH_APPROVED")
                if db.execute("SELECT 1 FROM product_localizations WHERE official_sku=? AND language='zh'", (sku,)).fetchone() is None:
                    db.execute("INSERT INTO product_localizations(official_sku,language,updated_at,source_hash,last_commit_id,applied_commit_id) VALUES(?,?,?,?,?,?)", (sku, "zh", now, source_hash, commit_id, commit_id))
                source_column = {"name": "name_source", "cat1": "cat1_source", "cat2": "cat2_source", "spec": "spec_source", "description": "description_source", "details": "details_source"}[field]
                db.execute(f"UPDATE product_localizations SET {field}=?,{source_column}=?,updated_at=?,last_commit_id=?,applied_commit_id=?,source_hash=? WHERE official_sku=? AND language='zh'", (new_value, patch_source, now, commit_id, commit_id, source_hash, sku))
                field_hash = localization_field_source_hash(
                    {"name_es": es[0], "cat1_es": es[1], "cat2_es": es[2], "spec_es": es[3], "desc_es": es[4], "details_es": es[5]},
                    field,
                )
                values = {"official_sku": sku, "language": "zh", field: new_value,
                          f"{field}_source": patch_source, f"{field}_review_status": "APPROVED",
                          f"{field}_freshness_status": "CURRENT", f"{field}_source_hash": field_hash,
                          f"{field}_approved_by": approval_actor or actor, f"{field}_approved_at": approval_at or now,
                          f"{field}_applied_commit_id": commit_id}
                sync_localization_field_provenance(db, values, commit_id=commit_id, now=now)
                evidence = {"commit_id": commit_id, "run_id": run_id, "official_sku": sku, "field_name": field,
                            "before_hash": hashlib.sha256(str(patch.get("old_value") or "").encode()).hexdigest(),
                            "after_hash": hashlib.sha256(str(new_value or "").encode()).hexdigest(), "source_hash": source_hash}
                _append_event(db, patch["patch_id"], "PATCH_APPLIED", actor, evidence, now)
            # Unit price is deterministic display normalization, not an AI
            # localization patch. It remains outside the six-field patch
            # contract while sharing this atomic transaction.
            for sku, unit_price in (unit_prices or {}).items():
                if unit_price is None:
                    continue
                db.execute(
                    "UPDATE product_localizations SET unit_price=?,unit_price_source='DETERMINISTIC_FORMAT',updated_at=?,last_commit_id=?,applied_commit_id=? WHERE official_sku=? AND language='zh'",
                    (str(unit_price), now, commit_id, commit_id, str(sku)),
                )
            if unit_prices:
                db.execute(
                    "UPDATE product_localizations SET freshness_status=COALESCE(freshness_status,'CURRENT') WHERE official_sku IN ({}) AND language='zh'".format(",".join("?" for _ in unit_prices)),
                    tuple(str(sku) for sku in unit_prices),
                )
            commit_staged_transaction(db, batch, commit_id)
        except Exception:
            db.rollback(); raise
    return {"status": "SUCCESS", "commit_id": commit_id, "base_commit_id": expected_base_commit_id,
            "run_id": run_id, "applied_fields": len(patch_rows), "applied_skus": len({r[0]["official_sku"] for r in patch_rows})}


def mark_export_sync(path: Path, commit_id: str, *, master: Path, known: Path, offline: Path) -> dict[str, Any]:
    """Mark compatibility projections as synchronized after verifying files.

    This never creates or edits the projections.  Generation remains the
    responsibility of the existing Excel/CSV writer; this function records an
    auditable, content-addressed acknowledgement in SQLite.
    """
    files = {"master": Path(master), "known": Path(known), "offline": Path(offline)}
    hashes: dict[str, str | None] = {}
    missing: list[str] = []
    for name, file_path in files.items():
        if not file_path.exists():
            missing.append(name)
            hashes[name] = None
        else:
            hashes[name] = hashlib.sha256(file_path.read_bytes()).hexdigest()
    status = "SUCCESS" if not missing else "PENDING"
    error = None if not missing else "MISSING_PROJECTION:" + ",".join(missing)
    from .connection import connect

    with connect(Path(path)) as db:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT * FROM export_sync WHERE commit_id=?", (commit_id,)).fetchone()
        if current is None:
            raise ProductionDatabaseError("EXPORT_SYNC_COMMIT_MISSING")
        if str(current["status"]) == "SUPERSEDED":
            raise ProductionDatabaseError("EXPORT_SYNC_COMMIT_SUPERSEDED")
        if (status == "SUCCESS" and current["status"] == "SUCCESS" and current["error"] is None and
            all(current[name + "_status"] == "SUCCESS" and current[name + "_sha256"] == hashes[name]
                for name in files)):
            return {"commit_id": commit_id, "status": status, "missing": missing, "hashes": hashes}
        db.execute(
            "UPDATE export_sync SET master_status=?,known_status=?,offline_status=?,master_sha256=?,known_sha256=?,offline_sha256=?,last_attempt_at=CURRENT_TIMESTAMP,error=?,status=? WHERE commit_id=?",
            ("SUCCESS" if "master" not in missing else "PENDING",
             "SUCCESS" if "known" not in missing else "PENDING",
             "SUCCESS" if "offline" not in missing else "PENDING",
             hashes["master"], hashes["known"], hashes["offline"], error, status, commit_id),
        )
    return {"commit_id": commit_id, "status": status, "missing": missing, "hashes": hashes}


def sync_pending_exports(path: Path, *, master: Path, known: Path, offline: Path,
                         commit_id: str | None = None) -> list[dict[str, Any]]:
    """Retry export-sync acknowledgements for pending SQLite commits."""
    if not Path(path).exists():
        raise ProductionDatabaseError("DB_MISSING")
    with connect(Path(path)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "export_sync" not in tables:
            raise ProductionDatabaseError("DB_V2_SCHEMA_REQUIRED")
        query = "SELECT commit_id FROM export_sync WHERE status IN ('PENDING','FAILED')"
        args: tuple[Any, ...] = ()
        if commit_id:
            query += " AND commit_id=?"
            args = (commit_id,)
        ids = [str(row[0]) for row in db.execute(query, args).fetchall()]
    return [mark_export_sync(Path(path), value, master=master, known=known, offline=offline) for value in ids]


def persist_image_manifest(path: Path, manifest_path: Path) -> dict[str, int]:
    """Mirror image manifest metadata into V2 without storing image bytes."""
    from ..images.assets import ImageManifest

    manifest = ImageManifest(Path(manifest_path))
    inserted = 0
    skipped = 0
    with connect(Path(path)) as db:
        try:
            db.execute("SELECT 1 FROM image_assets LIMIT 1")
        except sqlite3.OperationalError as exc:
            raise ProductionDatabaseError("DB_V2_IMAGE_TABLE_MISSING") from exc
        for record in manifest.records.values():
            product = db.execute("SELECT 1 FROM products WHERE official_sku=?", (record.sku,)).fetchone()
            if not product:
                skipped += 1
                continue
            db.execute(
                """INSERT INTO image_assets(official_sku,canonical_id,source_image_url,master_image_path,source_hash,master_hash,width,height,status,first_downloaded_at,last_checked_at,updated_at,error_type)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(official_sku) DO UPDATE SET canonical_id=excluded.canonical_id,source_image_url=excluded.source_image_url,
                   master_image_path=excluded.master_image_path,source_hash=excluded.source_hash,master_hash=excluded.master_hash,
                   width=excluded.width,height=excluded.height,status=excluded.status,first_downloaded_at=COALESCE(image_assets.first_downloaded_at, excluded.first_downloaded_at),
                   last_checked_at=excluded.last_checked_at,updated_at=excluded.updated_at,error_type=excluded.error_type""",
                (record.sku, record.canonical_id, record.source_image_url, record.master_image_path,
                 record.source_hash, record.master_hash, record.master_width or record.source_width,
                 record.master_height or record.source_height,
                 "AVAILABLE" if record.available else (
                     "DERIVATIVE_FAILED" if record.derivative_status == "FAILED" else record.download_status
                 ),
                 record.first_downloaded_at or record.last_downloaded_at, record.last_checked_at,
                 datetime.now(timezone.utc).isoformat(), record.error_type or None),
            )
            inserted += 1
    return {"manifest_records": len(manifest.records), "upserted": inserted, "skipped_unknown_product": skipped}


def validate_production_database(path: Path) -> dict[str, Any]:
    """Run invariant checks without mutating the database."""
    if not Path(path).exists():
        raise ProductionDatabaseError("DB_MISSING")
    with connect(Path(path)) as db:
        metadata = {row[0]: row[1] for row in db.execute("SELECT key,value FROM schema_metadata")}
        if metadata.get("schema_family") != "ACTION_SQLITE_DATA" or metadata.get("schema_version") != "2.0.0":
            raise ProductionDatabaseError("DB_V2_SCHEMA_REQUIRED")
        integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
        foreign_keys = db.execute("PRAGMA foreign_key_check").fetchall()
        if integrity != "ok":
            raise ProductionDatabaseError("DB_INTEGRITY_FAILED")
        if foreign_keys:
            raise ProductionDatabaseError("DB_FOREIGN_KEY_FAILED")
        bad_presence = db.execute("SELECT COUNT(*) FROM observations WHERE presence_state NOT IN ('PRESENT','ABSENT','UNKNOWN')").fetchone()[0]
        if bad_presence:
            raise ProductionDatabaseError("DB_PRESENCE_STATE_FAILED")
        return {"integrity": "PASS", "foreign_keys": "PASS", "presence_states": "PASS",
                "products": db.execute("SELECT COUNT(*) FROM products").fetchone()[0],
                "observations": db.execute("SELECT COUNT(*) FROM observations").fetchone()[0],
                "commits": db.execute("SELECT COUNT(*) FROM commit_batches").fetchone()[0]}


def cutover_preflight(path: Path, *, master: Path, known: Path, offline: Path) -> dict[str, Any]:
    """Read-only gate for a Shadow database before an explicit cutover.

    This deliberately does not promote, migrate, or rewrite any file.  The
    caller must still choose the cutover window and perform the explicit
    promotion after this check passes.
    """
    validation = validate_production_database(Path(path))
    with connect(Path(path)) as db:
        role = db.execute("SELECT value FROM schema_metadata WHERE key='database_role'").fetchone()
        pending = db.execute("SELECT COUNT(*) FROM export_sync WHERE status IN ('PENDING','FAILED')").fetchone()[0]
    if not role or role[0] != "SHADOW":
        raise ProductionDatabaseError("CUTOVER_REQUIRES_SHADOW_DATABASE")
    if pending:
        raise ProductionDatabaseError("CUTOVER_EXPORT_SYNC_PENDING")
    for label, candidate in (("master", master), ("known", known), ("offline", offline)):
        if not Path(candidate).exists():
            raise ProductionDatabaseError(f"CUTOVER_PROJECTION_MISSING:{label}")
    from .parity import compare_with_legacy_files
    parity = compare_with_legacy_files(
        {"paths": {"master": Path(master), "state": Path(known).parent}},
        db_path=Path(path),
    )
    if parity["status"] != "PASS":
        raise ProductionDatabaseError("CUTOVER_PARITY_FAILED")
    return {
        "status": "PASS", "database_role": "SHADOW", "pending_export_sync": pending,
        "validation": validation, "parity": parity,
    }


def import_legacy_baseline_v2(db_path: Path, *, master_path: Path, state_dir: Path, observed_at: str) -> str:
    """Build a V2 baseline from the legacy read-only Master/State files.

    This is an explicit migration command, not part of daily collection. The
    source files are never modified and the resulting bundle is committed once
    with an auditable BASELINE run id.
    """
    from ..excel.reader import load_current, load_long_term_official, read_price_history, read_event_history
    from ..state import load_known_skus

    current = load_current(Path(master_path))
    known = load_known_skus(Path(state_dir))
    product_by_sku = {str(r.get("sku") or "").strip(): dict(r) for r in current.values() if str(r.get("sku") or "").strip()}
    for sku, record in known.items():
        product_by_sku.setdefault(sku, {"sku": sku, "canonical_id": record.get("canonical_id"), "status": record.get("last_status", "OFFLINE"), "last_seen": record.get("last_seen_date")})
    # Preserve every official long-term identity so historical price/event
    # rows never become orphaned merely because the SKU is not in today's
    # known_skus projection.  These identities do not receive observations or
    # lifecycle rows unless they are present in known_skus.
    try:
        long_term = load_long_term_official(Path(master_path))
    except (KeyError, ValueError):
        long_term = {}
    for sku, record in long_term.items():
        product_by_sku.setdefault(sku, {
            "sku": sku, "canonical_id": record.get("canonical_id"),
            "name_es": record.get("name_es"), "name_zh": record.get("name_zh"),
            "product_url": record.get("product_url"), "first_seen": record.get("first_seen"),
            "last_seen": record.get("last_seen"), "status": record.get("status") or "HISTORICAL",
        })
    products = tuple(product_by_sku.values())
    lifecycle = []
    for sku, record in known.items():
        lifecycle.append({
            "sku": sku,
            "canonical_id": record.get("canonical_id"),
            "first_seen": record.get("first_seen_date"),
            "last_seen": record.get("last_seen_date"),
            "current_status": record.get("last_status", "ACTIVE"),
            "missing_count": record.get("missing_count", 0),
            "last_missing_date": record.get("last_missing_date"),
            "offline_date": record.get("offline_date"),
            "last_state_observation_date": record.get("last_state_observation_date"),
            "ever_offline": record.get("ever_offline", False),
            "last_run_id": record.get("last_run_id"),
        })
    baseline_run_id = f"BASELINE_{observed_at}"
    try:
        price_rows = read_price_history(Path(master_path))
    except KeyError:
        price_rows = []
    try:
        event_rows = read_event_history(Path(master_path))
    except KeyError:
        event_rows = []
    prices = tuple(_legacy_price_event(row, baseline_run_id) for row in price_rows
                   if str(row.get("SKU") or "").strip())
    events = tuple(_legacy_event(row, baseline_run_id) for row in event_rows
                   if str(row.get("SKU") or "").strip())
    reviews = tuple(_review_row(row, baseline_run_id, index) for index, row in enumerate(_read_master_sheet(Path(master_path), "06_REVIEW_QUEUE"), start=2))
    current_sku_set = set(current)
    bundle = CommitBundle(
        run_id=baseline_run_id, observation_date=observed_at, qa_state="PASS",
        current_products=tuple(products), lifecycle_updates=tuple(lifecycle),
        observations=tuple({"run_id": baseline_run_id, "sku": str(r.get("sku")), "observation_date": observed_at,
                            "presence_state": "PRESENT", "observation_complete": True, "absence_capable": True}
                           for r in products if str(r.get("sku") or "") in current_sku_set),
        price_events=prices, event_events=events, review_rows=reviews,
        run_record={"dry_run": False, "source": "legacy_baseline"}, snapshot_path=str(master_path),
    )
    target = Path(db_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    # The shipped V1 mirror uses incompatible ``products``/``runs`` schemas;
    # SQLite cannot upgrade those tables with CREATE IF NOT EXISTS.  Build a
    # new V2 database beside the target and atomically replace it only after a
    # complete commit.  The caller is responsible for keeping the old target
    # backup (the CLI cutover workflow does this first).
    staged: Path | None = None
    if target.exists() and not _is_v2_database(target):
        staged = target.with_name(f".{target.name}.{uuid.uuid4().hex}.v2")
    commit_path = staged or target
    try:
        commit_id = ProductionWriter(commit_path).commit(bundle)
        _import_master_run_log(commit_path, master_path, baseline_run_id)
        _record_unmatched_event_rows(commit_path, event_rows)
        if staged is not None:
            os.replace(staged, target)
        return commit_id
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def _is_v2_database(path: Path) -> bool:
    """Return whether a database carries the V2 identity metadata."""
    try:
        with connect(Path(path)) as db:
            row = db.execute(
                "SELECT value FROM schema_metadata WHERE key='schema_family'"
            ).fetchone()
    except sqlite3.Error:
        return False
    return bool(row and row[0] == "ACTION_SQLITE_DATA")


def _read_master_sheet(path: Path, sheet: str) -> list[dict[str, Any]]:
    """Read a legacy Master sheet as dictionaries without mutating the file."""
    from openpyxl import load_workbook

    wb = load_workbook(Path(path), read_only=True, data_only=True)
    try:
        if sheet not in wb.sheetnames:
            return []
        ws = wb[sheet]
        header = [cell.value for cell in ws[1]]
        return [dict(zip(header, row)) for row in ws.iter_rows(min_row=2, values_only=True)]
    finally:
        wb.close()


def _review_row(row: Mapping[str, Any], run_id: str, source_row: int = 0) -> dict[str, Any]:
    payload = {**dict(row), "_source_row": source_row}
    return {"review_id": _event_key(run_id, payload, "review"),
            "sku": str(row.get("SKU") or "").strip(),
            "issue_type": row.get("问题类型") or "DATA_INCONSISTENCY",
            "evidence": row.get("证据"), "suggested_action": row.get("建议动作")}


def _legacy_price_event(row: Mapping[str, Any], run_id: str) -> dict[str, Any]:
    return {"canonical_id": row.get("Canonical_ID"), "sku": row.get("SKU"),
            "date": row.get("日期"), "old_price": row.get("旧售价 (€)"),
            "new_price": row.get("新售价 (€)"), "change_type": row.get("变化类型"),
            "run_id": run_id}


def _legacy_event(row: Mapping[str, Any], run_id: str) -> dict[str, Any]:
    return {"canonical_id": row.get("Canonical_ID"), "sku": row.get("SKU"),
            "date": row.get("日期"), "event_type": row.get("事件类型"),
            "old_value": row.get("旧值"), "new_value": row.get("新值"),
            "evidence": row.get("备注"), "run_id": run_id}


def _import_master_run_log(path: Path, master_path: Path, baseline_run_id: str) -> None:
    """Import historical run metadata and preserve source statistics in evidence."""
    rows = _read_master_sheet(Path(master_path), "05_RUN_LOG")
    if not rows:
        return
    with connect(Path(path)) as db:
        for row in rows:
            run_id = str(row.get("Run ID") or "").strip()
            if not run_id:
                continue
            run_date = _date_text(row.get("运行日期"))
            started = _join_datetime(run_date, row.get("开始时间"))
            ended = _join_datetime(run_date, row.get("结束时间"))
            db.execute(
                "INSERT OR IGNORE INTO runs(run_id,run_date,status,qa_state,dry_run,started_at,ended_at,schema_version) VALUES(?,?,?,?,?,?,?,?)",
                (run_id, run_date, "COMMITTED", row.get("QA状态") or "PASS", 0, started, ended, "2.0.0"),
            )
            evidence = json.dumps({"source": "legacy_master", "source_sheet": "05_RUN_LOG", "row": row},
                                  ensure_ascii=False, sort_keys=True, default=str)
            db.execute("INSERT OR IGNORE INTO run_evidence(run_id,snapshot_path,snapshot_hash,evidence_json) VALUES(?,?,?,?)",
                       (run_id, str(master_path), None, evidence))


def _record_unmatched_event_rows(path: Path, rows: Iterable[Mapping[str, Any]]) -> None:
    """Retain audit evidence for archive events without an official SKU."""
    with connect(Path(path)) as db:
        for row in rows:
            if str(row.get("SKU") or "").strip():
                continue
            details = json.dumps(dict(row), ensure_ascii=False, sort_keys=True, default=str)
            db.execute(
                "INSERT INTO migration_source_issues(source_name,issue_type,entity_id,details) VALUES(?,?,?,?)",
                ("04_EVENT_HISTORY", "OFFICIAL_SKU_UNMATCHED", row.get("Canonical_ID"), details),
            )


def _date_text(value: Any) -> str:
    if hasattr(value, "date"):
        value = value.date()
    return str(value or "")[:10]


def _join_datetime(run_date: str, value: Any) -> str:
    text = str(value or "")
    return f"{run_date}T{text}" if run_date and text and "T" not in text else (text or run_date)
