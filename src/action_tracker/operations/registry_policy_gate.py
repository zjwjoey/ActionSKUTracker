"""Recheck Workflow V2 auto-policy decisions inside the write transaction."""
from __future__ import annotations

import json
from ..database.repository import _localization_source_values
from ..knowledge.approval import LOW_RISK_FIELDS
from ..localization.contracts import SOURCE_TO_CANONICAL
from ..services.hashing import localization_source_hash
from .storage_foundation import StorageError, database_identity


def validate_policy_decision(db, decision: dict, context: dict, *, prior_review_status: str | None = None) -> dict:
    if (not db.in_transaction or type(context.get('source_ready')) is not bool or
        type(context.get('auto_policy')) is not bool or not context.get('queue_run_id') or
        not context.get('source_commit_id')):
        raise StorageError('REGISTRY_POLICY_CONTEXT_INVALID')
    if database_identity(db)['commit_id'] != context['source_commit_id']:
        raise StorageError('REGISTRY_POLICY_HEAD_CHANGED')
    if decision.get('policy_id') != 'QWEN_AUTO_VALIDATE_V1' or decision.get('policy_version') != 'QWEN_AUTO_VALIDATE_V1':
        raise StorageError('REGISTRY_POLICY_VERSION_INVALID')
    revision = decision.get('revision_id')
    row = db.execute('''SELECT s.official_sku,u.field_name,u.unit_id,r.source_hash,r.qa_status,
        r.canonical_qa_status,r.review_status,u.current_revision_id,u.freshness_status,
        s.source_hash,r.target_hash,r.approved_by FROM translation_revisions r JOIN translation_units u ON u.unit_id=r.unit_id
        JOIN translation_source_versions s ON s.source_version_id=u.source_version_id WHERE r.revision_id=?''', (revision,)).fetchone()
    if (row is None or row[7] != revision or str(row[8]).upper() != 'FRESH' or not row[3] or row[3] != row[9] or
        decision.get('sku') != row[0] or decision.get('field') != row[1] or decision.get('unit_id') != row[2] or
        decision.get('source_hash') != row[3] or decision.get('qa_status') != row[4] or
        decision.get('canonical_qa_status') != row[5] or decision.get('target_hash') != row[10]):
        raise StorageError('REGISTRY_POLICY_SOURCE_CHANGED')
    canonical = SOURCE_TO_CANONICAL.get(str(row[1]), str(row[1]))
    queued = db.execute("SELECT 1 FROM translation_queue WHERE run_id=? AND official_sku=? AND source_hash=? "
                        "AND requested_fields=? AND status='COMPLETED' LIMIT 1",
                        (context['queue_run_id'], row[0], row[3], canonical)).fetchone()
    if queued is None:
        raise StorageError('REGISTRY_POLICY_QUEUE_NOT_COMPLETED')
    official = db.execute('''SELECT p.name_es,es.name,es.cat1,es.cat2,es.spec,es.description,es.details
        FROM products p LEFT JOIN product_localizations es ON es.official_sku=p.official_sku AND es.language='es'
        WHERE p.official_sku=?''', (row[0],)).fetchone()
    if official is None or localization_source_hash(_localization_source_values(official[0], official[1:])) != row[3]:
        raise StorageError('REGISTRY_POLICY_OFFICIAL_SOURCE_CHANGED')
    ready = context['source_ready'] and str(row[4] or '').upper() == 'PASS' and str(row[5] or 'NOT_RUN').upper() in {'PASS','NOT_REQUIRED'}
    if prior_review_status is not None and (str(row[6]).upper() != 'APPROVED' or row[11] != 'human:workflow-v2-auto-policy'):
        raise StorageError('REGISTRY_POLICY_RESTORED_APPROVAL_INVALID')
    review_status = prior_review_status if prior_review_status is not None else row[6]
    human = ready and str(review_status or '').upper() in {'APPROVED','HUMAN_APPROVED','HUMAN_REVIEWED','LOCKED'}
    expected = ('HUMAN_APPROVED' if human else 'AUTO_VALIDATED' if ready and context['auto_policy'] and
                canonical in LOW_RISK_FIELDS else 'REVIEW_REQUIRED')
    if decision.get('decision') != expected:
        raise StorageError('REGISTRY_POLICY_DECISION_CHANGED')
    blockers = db.execute("SELECT COUNT(*) FROM translation_qa_findings WHERE revision_id=? AND status='OPEN' "
                          "AND severity IN ('BLOCKER','ERROR','HIGH')", (revision,)).fetchone()[0]
    if expected == 'AUTO_VALIDATED' and (blockers or str(review_status or '').upper() in {'REJECTED','SUPERSEDED','STALE'}):
        raise StorageError('REGISTRY_POLICY_QA_BLOCKED')
    return {'decision':expected, 'revision_id':revision, 'sku':row[0], 'field':row[1],
            'source_hash':row[3], 'target_hash':row[10], 'review_status':review_status}


def verify_restored_policy_result(db, decision: dict, context: dict) -> None:
    event_type = 'AUTO_VALIDATED' if decision.get('decision') == 'AUTO_VALIDATED' else 'POLICY_REVIEW_REQUIRED'
    rows = db.execute('SELECT evidence_json FROM translation_revision_events WHERE revision_id=? AND event_type=? '
                      'AND actor=? ORDER BY rowid DESC',
                      (decision.get('revision_id'), event_type, 'workflow-v2:auto-policy')).fetchall()
    expected_id = decision.get('decision_id')
    evidence = next((json.loads(row[0]) for row in rows if json.loads(row[0]).get('decision_id') == expected_id), None)
    if (not evidence or evidence.get('decision') != decision.get('decision') or
        evidence.get('policy_id') != decision.get('policy_id') or
        evidence.get('policy_version') != decision.get('policy_version') or
        evidence.get('source_hash') != decision.get('source_hash')):
        raise StorageError('REGISTRY_POLICY_RESTORED_EVIDENCE_MISSING')
    previous = evidence.get('review_status') if decision.get('decision') == 'AUTO_VALIDATED' else None
    validate_policy_decision(db, decision, context, prior_review_status=previous)
