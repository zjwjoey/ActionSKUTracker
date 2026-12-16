"""Recheck immutable manual approval inputs before and after prepared replay."""
from ..database.repository import _localization_source_values
from ..localization.hashes import value_hash
from ..services.hashing import localization_source_hash
from .storage_foundation import StorageError


def validate_owner_approval(db, payload: dict, evidence: dict, *, restored: bool) -> dict:
    revisions = payload.get('revision_ids')
    actor, edits = payload.get('actor'), payload.get('owner_edits') or {}
    expected = payload.get('expected_target_hashes') or {}
    checks = evidence.get('verified_revisions')
    if (not isinstance(actor, str) or not actor.startswith('human:') or
        not isinstance(revisions, list) or not revisions or len(revisions) != len(set(revisions)) or
        evidence.get('state') != 'PASS' or evidence.get('original_approval_gates') != 'RECHECKED_IN_TRANSACTION' or
        not isinstance(checks, list) or any(not isinstance(item, dict) for item in checks) or
        [item.get('revision_id') for item in checks] != revisions or
        not isinstance(edits, dict) or set(edits) - set(revisions) or set(expected) - set(revisions)):
        raise StorageError('OWNER_PREPARED_EVIDENCE_INVALID')
    approved = {}
    for revision, check in zip(revisions, checks):
        row = db.execute('''SELECT r.source_hash,r.target_hash,u.current_revision_id,u.freshness_status,
            s.source_hash,s.official_sku,u.field_name,u.unit_id,r.target_text,r.qa_status,
            r.canonical_qa_status,r.review_status FROM translation_revisions r
            JOIN translation_units u ON u.unit_id=r.unit_id
            JOIN translation_source_versions s ON s.source_version_id=u.source_version_id
            WHERE r.revision_id=?''', (revision,)).fetchone()
        if (row is None or not row[0] or row[0] != row[4] or row[3] != 'FRESH' or
            row[0] != check.get('source_hash') or row[1] != check.get('target_hash') or
            row[5] != check.get('sku') or row[6] != check.get('field_name') or
            (revision in expected and row[1] != expected[revision])):
            raise StorageError('OWNER_PREPARED_SOURCE_CHANGED')
        official = db.execute('''SELECT p.name_es,es.name,es.cat1,es.cat2,es.spec,es.description,es.details
            FROM products p LEFT JOIN product_localizations es ON es.official_sku=p.official_sku AND es.language='es'
            WHERE p.official_sku=?''', (row[5],)).fetchone()
        if official is None or localization_source_hash(_localization_source_values(official[0], official[1:])) != row[0]:
            raise StorageError('OWNER_PREPARED_OFFICIAL_SOURCE_CHANGED')
        new_id = check.get('approved_revision_id')
        if not isinstance(new_id, str) or not new_id:
            raise StorageError('OWNER_PREPARED_RESULT_INVALID')
        edit = edits.get(revision)
        target = edit.get('target_text') if isinstance(edit, dict) else row[8]
        if not isinstance(target, str) or not target.strip():
            raise StorageError('OWNER_PREPARED_TARGET_INVALID')
        if not restored:
            if (row[2] != revision or str(row[9]).upper() != 'PASS' or
                str(row[10] or 'NOT_RUN').upper() not in {'PASS','NOT_REQUIRED'} or
                str(row[11]).upper() in {'REJECTED','SUPERSEDED','STALE'} or
                db.execute("SELECT 1 FROM translation_qa_findings WHERE revision_id=? AND status='OPEN' AND severity IN ('BLOCKER','ERROR','HIGH')", (revision,)).fetchone()):
                raise StorageError('OWNER_PREPARED_QA_BLOCKED')
            if edit is not None and target != row[8] and str(row[11]).upper() in {'APPROVED','HUMAN_REVIEWED','LOCKED'}:
                raise StorageError('OWNER_PREPARED_EDIT_ALREADY_APPROVED')
        else:
            new = db.execute('''SELECT target_text,target_hash,source_hash,review_status,approved_by,qa_status,
                canonical_qa_status,parent_revision_id FROM translation_revisions WHERE revision_id=?''', (new_id,)).fetchone()
            if (new is None or new[0] != target or new[1] != value_hash(target) or new[2] != row[0] or
                new[3] != 'APPROVED' or new[4] != actor or new[5] != 'PASS' or
                str(new[6] or 'NOT_RUN').upper() not in {'PASS','NOT_REQUIRED'} or row[2] != new_id or
                (new_id != revision and new[7] != revision) or
                db.execute("SELECT 1 FROM translation_qa_findings WHERE revision_id=? AND status='OPEN' AND severity IN ('BLOCKER','ERROR','HIGH')", (new_id,)).fetchone() or
                db.execute("SELECT 1 FROM translation_revision_events WHERE revision_id=? AND event_type='APPROVED' AND actor=?", (new_id, actor)).fetchone() is None):
                raise StorageError('OWNER_PREPARED_RESULT_INVALID')
        approved[revision] = new_id
    return approved
