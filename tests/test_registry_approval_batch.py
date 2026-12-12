"""CI_SAFE: one approval task stages and restores its uncovered registry facts."""
import sqlite3
import csv
from datetime import date
from pathlib import Path

import pytest

from action_tracker.database.connection import connect
from action_tracker.database.storage_ledger import initialize_storage_ledger
from action_tracker.localization.registry.repository import LocalizationRegistry
from action_tracker.operations import registry_approval_batch as module
from action_tracker.operations.backup_manager import BackupManager
from action_tracker.operations.backup_restore import BackupRestoreManager
from action_tracker.operations.batch_staging import BatchStagingManager
from action_tracker.operations.batch_recovery import BatchRecovery
from action_tracker.operations.storage_foundation import StorageError
from action_tracker.operations.storage_foundation import read_database
from action_tracker.operations.projection_batch_evidence import ProjectionBatchEvidence
from action_tracker.database.production import apply_approved_localization_patches, mark_export_sync
from test_localization_correction_apply import _primary


def prepared(tmp_path):
    path = _primary(tmp_path)
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        initialize_storage_ledger(db)
    manager = BackupManager(path, tmp_path / 'archive', reserve_bytes=0)
    manager.run(date(2026, 9, 8))
    registry = LocalizationRegistry(path, role='PRIMARY')
    registry.ingest_records([{'sku':'1001', 'name_es':'Producto', 'cat1_es':'Hogar',
                              'cat2_es':'Almacenamiento', 'spec_es':'2 unidades',
                              'desc_es':'Descripción', 'details_es':'Detalles'}],
                            source_run_id='uncovered', observed_at='2026-09-08')
    with connect(path) as db:
        unit = db.execute("SELECT unit_id FROM translation_units WHERE field_name='name_es'").fetchone()[0]
        source_hash = db.execute("SELECT source_hash FROM translation_source_versions WHERE official_sku='1001'").fetchone()[0]
    revision = registry.record_revision(unit_id=unit, target_text='商品', provider='fixture', model='fixture',
        request_hash='r', response_hash='s', source_hash=source_hash, qa_status='PASS', review_status='PENDING')
    registry.close()
    return path, manager, revision


def test_approval_task_restores_uncovered_revision_and_every_table(tmp_path):
    path, manager, revision = prepared(tmp_path)
    result = module.apply_approval_task(manager, 'approval-task', [revision], actor='human:fixture')
    assert result['status'] == 'COMMITTED'
    with pytest.raises(StorageError, match='PRIOR_RECEIPT_REQUIRES_RECONCILE'):
        module.apply_approval_task(manager, 'approval-task', [revision], actor='human:fixture')
    root = tmp_path / 'restore'
    candidate = BackupRestoreManager(manager, root).restore('candidate.sqlite3')['target']
    staging = BatchStagingManager(manager.root / 'registry_tasks')
    with pytest.raises(StorageError, match='TARGET_UNSAFE'):
        module.restore_approval_task(path, staging, 'approval-task', primary=path, restore_root=tmp_path)
    restored = module.restore_approval_task(candidate, staging, 'approval-task', primary=path, restore_root=root)
    assert restored['status'] == 'RESTORED'
    assert module.restore_approval_task(candidate, staging, 'approval-task', primary=path, restore_root=root)['status'] == 'ALREADY_RESTORED'
    with sqlite3.connect(path) as source, sqlite3.connect(candidate) as target:
        names = [r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        for name in names:
            quoted = '"' + name.replace('"', '""') + '"'
            assert sorted(map(repr, source.execute(f'SELECT * FROM {quoted}').fetchall())) == sorted(
                map(repr, target.execute(f'SELECT * FROM {quoted}').fetchall())), name


def test_receipt_interruption_never_repeats_approval_and_can_reconcile(tmp_path, monkeypatch):
    path, manager, revision = prepared(tmp_path)
    publish = module._publish_json
    def fail_receipt(path, value):
        if path.name == 'registry_committed.json':
            raise OSError('injected')
        return publish(path, value)
    monkeypatch.setattr(module, '_publish_json', fail_receipt)
    result = module.apply_approval_task(manager, 'approval-task', [revision], actor='human:fixture')
    assert result['status'] == 'COMMITTED_RECEIPT_PENDING'
    with pytest.raises(StorageError, match='TASK_ALREADY_EXISTS'):
        module.apply_approval_task(manager, 'approval-task', [revision], actor='human:fixture')
    monkeypatch.setattr(module, '_publish_json', publish)
    assert module.reconcile_approval_receipt(manager, 'approval-task')['status'] == 'RECONCILED'
    assert module.reconcile_approval_receipt(manager, 'approval-task')['status'] == 'RECONCILED'
    with connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM translation_revision_events WHERE revision_id=? AND event_type='APPROVED'", (revision,)).fetchone()[0] == 1


def test_approval_gate_failure_leaves_no_task_commit(tmp_path):
    path, manager, revision = prepared(tmp_path)
    with connect(path) as db:
        db.execute("UPDATE translation_revisions SET qa_status='FAIL' WHERE revision_id=?", (revision,))
    with pytest.raises(StorageError, match='QA_BLOCKED'):
        module.apply_approval_task(manager, 'blocked-task', [revision], actor='human:fixture')
    with connect(path) as db:
        assert db.execute('SELECT review_status FROM translation_revisions WHERE revision_id=?', (revision,)).fetchone()[0] == 'PENDING'
        assert db.execute('SELECT COUNT(*) FROM schema_metadata WHERE key=?', (module._marker_key('blocked-task'),)).fetchone()[0] == 0


def test_stale_or_unbound_revision_cannot_be_approved(tmp_path):
    path, manager, revision = prepared(tmp_path)
    with connect(path) as db:
        db.execute("UPDATE translation_units SET freshness_status='STALE' WHERE current_revision_id=?", (revision,))
    with pytest.raises(StorageError, match='SOURCE_NOT_CURRENT'):
        module.apply_approval_task(manager, 'stale-task', [revision], actor='human:fixture')
    with connect(path) as db:
        assert db.execute('SELECT review_status FROM translation_revisions WHERE revision_id=?', (revision,)).fetchone()[0] == 'PENDING'
        db.execute("UPDATE translation_units SET freshness_status='FRESH' WHERE current_revision_id=?", (revision,))
        db.execute("UPDATE translation_revisions SET source_hash='wrong' WHERE revision_id=?", (revision,))
    with pytest.raises(StorageError, match='SOURCE_NOT_CURRENT'):
        module.apply_approval_task(manager, 'unbound-task', [revision], actor='human:fixture')


def test_changed_official_source_blocks_approval(tmp_path):
    path, manager, revision = prepared(tmp_path)
    with connect(path) as db:
        db.execute("UPDATE product_localizations SET spec='changed' WHERE official_sku='1001' AND language='es'")
    with pytest.raises(StorageError, match='OFFICIAL_SOURCE_CHANGED'):
        module.apply_approval_task(manager, 'changed-source', [revision], actor='human:fixture')


def test_owner_edit_and_approval_are_staged_together(tmp_path):
    path, manager, parent = prepared(tmp_path)
    result = module.apply_approval_task(manager, 'edited-task', [parent], actor='human:fixture',
        owner_edits={parent:{'target_text':'新名称', 'owner_note':'reviewed'}})
    edited = result['approved_revision_ids'][parent]
    assert edited != parent
    with connect(path) as db:
        row = db.execute('SELECT target_text,review_status,parent_revision_id FROM translation_revisions WHERE revision_id=?', (edited,)).fetchone()
        assert tuple(row) == ('新名称', 'APPROVED', parent)
    root = tmp_path / 'restore'
    candidate = BackupRestoreManager(manager, root).restore('candidate.sqlite3')['target']
    module.restore_approval_task(candidate, BatchStagingManager(manager.root / 'registry_tasks'),
                                 'edited-task', primary=path, restore_root=root)
    with connect(Path(candidate)) as db:
        row = db.execute('SELECT target_text,review_status,parent_revision_id FROM translation_revisions WHERE revision_id=?', (edited,)).fetchone()
        assert tuple(row) == ('新名称', 'APPROVED', parent)


def test_owner_edit_does_not_bypass_parent_qa(tmp_path):
    path, manager, parent = prepared(tmp_path)
    with connect(path) as db:
        db.execute("UPDATE translation_revisions SET qa_status='FAIL' WHERE revision_id=?", (parent,))
    with pytest.raises(StorageError, match='QA_BLOCKED'):
        module.apply_approval_task(manager, 'bad-edit', [parent], actor='human:fixture',
                                   owner_edits={parent:{'target_text':'新名称'}})
    with connect(path) as db:
        assert db.execute('SELECT COUNT(*) FROM translation_revisions WHERE parent_revision_id=?', (parent,)).fetchone()[0] == 0


def test_one_blocked_field_rolls_back_whole_approval_task(tmp_path):
    path, manager, first = prepared(tmp_path)
    registry = LocalizationRegistry(path, role='PRIMARY')
    with connect(path) as db:
        unit = db.execute("SELECT unit_id FROM translation_units WHERE field_name='cat1_es'").fetchone()[0]
        source_hash = db.execute("SELECT source_hash FROM translation_source_versions WHERE official_sku='1001'").fetchone()[0]
    blocked = registry.record_revision(unit_id=unit, target_text='家居', provider='fixture', model='fixture',
        request_hash='r2', response_hash='s2', source_hash=source_hash, qa_status='FAIL', review_status='PENDING')
    registry.close()
    with pytest.raises(StorageError, match='QA_BLOCKED'):
        module.apply_approval_task(manager, 'mixed-task', [first, blocked], actor='human:fixture')
    with connect(path) as db:
        assert db.execute('SELECT review_status FROM translation_revisions WHERE revision_id=?', (first,)).fetchone()[0] == 'PENDING'
        assert db.execute("SELECT COUNT(*) FROM translation_revision_events WHERE revision_id=? AND event_type='APPROVED'", (first,)).fetchone()[0] == 0
        assert db.execute('SELECT COUNT(*) FROM schema_metadata WHERE key=?', (module._marker_key('mixed-task'),)).fetchone()[0] == 0


def test_task_plan_distinguishes_uncovered_covered_and_unconfirmed(tmp_path):
    path, manager, revision = prepared(tmp_path)
    result = module.apply_approval_task(manager, 'approval-task', [revision], actor='human:fixture')
    tasks = BatchStagingManager(manager.root / 'registry_tasks')
    before = manager._paths(manager._current()[0])[1]
    with read_database(before, immutable=True) as db:
        plan = module.plan_approval_tasks(db, tasks)
    assert plan['covered_sequence'] == 0 and plan['confirmed'][0]['sequence'] == 1
    assert plan['confirmed'][0]['task_id'] == result['task_id']
    tasks.stage(batch_id='unconfirmed', source_type='REGISTRY_APPROVAL_TASK', base_commit_id='C1',
                payload={'task_id':'unconfirmed'}, qa_evidence={'state':'PASS'}, source_manifest={'fixture':'yes'})
    with read_database(before, immutable=True) as db:
        assert module.plan_approval_tasks(db, tasks)['unconfirmed'] == ['unconfirmed']
    # A later full backup covers the committed approval but not the unfinished task.
    manager.run(date(2026, 9, 9))
    after = manager._paths(manager._current()[0])[1]
    with read_database(after, immutable=True) as db:
        plan = module.plan_approval_tasks(db, tasks)
    assert plan['covered_sequence'] == 1 and plan['confirmed'] == []
    assert plan['unconfirmed'] == ['unconfirmed']


def test_recovery_plan_replays_confirmed_approval_task_in_order(tmp_path):
    path, manager, revision = prepared(tmp_path)
    module.apply_approval_task(manager, 'approval-task', [revision], actor='human:fixture')
    root = tmp_path / 'restore'
    staging = BatchStagingManager(manager.root / 'batches')
    assert BatchRecovery(BackupRestoreManager(manager, root), staging).plan()['status'] == 'REVIEW_REQUIRED'
    recovery = BatchRecovery(BackupRestoreManager(manager, root), staging, experimental_daily_replay=True)
    plan = recovery.plan()
    assert plan['status'] == 'READY'
    assert plan['ordered_steps'] == [{'type':'approval', 'id':'approval-task'}]
    result = recovery.restore_and_replay('candidate.sqlite3')
    assert result['approval_tasks'] == ['approval-task'] and result['applied_batches'] == []
    with sqlite3.connect(path) as source, sqlite3.connect(result['target']) as target:
        names = [r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        for name in names:
            quoted = '"' + name.replace('"', '""') + '"'
            assert sorted(map(repr, source.execute(f'SELECT * FROM {quoted}').fetchall())) == sorted(
                map(repr, target.execute(f'SELECT * FROM {quoted}').fetchall())), name


def test_unconfirmed_approval_blocks_full_recovery_before_copy(tmp_path):
    path, manager, _ = prepared(tmp_path)
    tasks = BatchStagingManager(manager.root / 'registry_tasks')
    tasks.stage(batch_id='unconfirmed', source_type='REGISTRY_APPROVAL_TASK', base_commit_id='C1',
                payload={'task_id':'unconfirmed'}, qa_evidence={'state':'PASS'}, source_manifest={'fixture':'yes'})
    root = tmp_path / 'restore'
    recovery = BatchRecovery(BackupRestoreManager(manager, root),
                             BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    assert recovery.plan()['status'] == 'REVIEW_REQUIRED'
    with pytest.raises(StorageError, match='RECOVERY_APPROVAL_UNCONFIRMED'):
        recovery.restore_and_replay('candidate.sqlite3')
    assert not (root / 'candidate.sqlite3').exists()


def test_approval_task_then_apply_are_recovered_in_commit_order(tmp_path):
    from test_localization_correction_apply import _patch
    path, manager, revision = prepared(tmp_path)
    module.apply_approval_task(manager, 'approval-task', [revision], actor='human:fixture')
    staging = BatchStagingManager(manager.root / 'batches')
    _patch(path, 'approved-desc', 'description', '旧描述', '新描述', base='C1')
    applied = apply_approved_localization_patches(path, patch_ids=['approved-desc'],
        expected_base_commit_id='C1', actor='human', run_id='apply-task', staging=staging)
    projections = {name: tmp_path / (name + ('.xlsx' if name == 'master' else '.csv'))
                   for name in ('master', 'known', 'offline')}
    for name, file in projections.items():
        file.write_bytes(name.encode())
    mark_export_sync(path, applied['commit_id'], **projections)
    ProjectionBatchEvidence(manager.root / 'projection_batches').capture(path, staging.read('apply-task'), projections)
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'), staging,
                             experimental_daily_replay=True)
    plan = recovery.plan()
    assert plan['status'] == 'READY'
    assert plan['ordered_steps'] == [{'type':'approval', 'id':'approval-task'}, {'type':'business', 'id':'apply-task'}]
    result = recovery.restore_and_replay('candidate.sqlite3')
    with sqlite3.connect(path) as source, sqlite3.connect(result['target']) as candidate:
        names = [r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        for name in names:
            quoted = '"' + name.replace('"', '""') + '"'
            assert sorted(map(repr, source.execute(f'SELECT * FROM {quoted}').fetchall())) == sorted(
                map(repr, candidate.execute(f'SELECT * FROM {quoted}').fetchall())), name


def test_approval_sequence_gap_is_blocked_and_ordered_recovery_succeeds(tmp_path):
    path, manager, first = prepared(tmp_path)
    module.apply_approval_task(manager, 'task-one', [first], actor='human:fixture')
    registry = LocalizationRegistry(path, role='PRIMARY')
    with connect(path) as db:
        unit = db.execute("SELECT unit_id FROM translation_units WHERE field_name='cat1_es'").fetchone()[0]
        source_hash = db.execute("SELECT source_hash FROM translation_source_versions WHERE official_sku='1001'").fetchone()[0]
    second = registry.record_revision(unit_id=unit, target_text='家居', provider='fixture', model='fixture',
        request_hash='r2', response_hash='s2', source_hash=source_hash, qa_status='PASS', review_status='PENDING')
    registry.close()
    module.apply_approval_task(manager, 'task-two', [second], actor='human:fixture')
    root = tmp_path / 'restore'
    candidate = BackupRestoreManager(manager, root).restore('candidate.sqlite3')['target']
    staging = BatchStagingManager(manager.root / 'registry_tasks')
    with pytest.raises(StorageError, match='SEQUENCE_GAP'):
        module.restore_approval_task(candidate, staging, 'task-two', primary=path, restore_root=root)
    module.restore_approval_task(candidate, staging, 'task-one', primary=path, restore_root=root)
    with connect(Path(candidate)) as db:
        db.execute("UPDATE translation_revision_events SET actor='unexpected' WHERE revision_id=? AND event_type='APPROVED'", (first,))
    with pytest.raises(StorageError, match='INTERMEDIATE_MISMATCH'):
        module.restore_approval_task(candidate, staging, 'task-two', primary=path, restore_root=root)
    with connect(Path(candidate)) as db:
        db.execute("UPDATE translation_revision_events SET actor='human:fixture' WHERE revision_id=? AND event_type='APPROVED'", (first,))
    module.restore_approval_task(candidate, staging, 'task-two', primary=path, restore_root=root)
    with sqlite3.connect(path) as source, sqlite3.connect(candidate) as restored:
        names = [r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        for name in names:
            quoted = '"' + name.replace('"', '""') + '"'
            assert sorted(map(repr, source.execute(f'SELECT * FROM {quoted}').fetchall())) == sorted(
                map(repr, restored.execute(f'SELECT * FROM {quoted}').fetchall())), name


@pytest.mark.parametrize('edited', [False, True])
def test_owner_review_entry_stages_original_evidence_and_restores(tmp_path, edited):
    from action_tracker.workflow_v2.review_approval import apply_owner_decisions_csv
    path, manager, revision = prepared(tmp_path)
    registry = LocalizationRegistry(path, role='PRIMARY')
    with connect(path) as db:
        source_hash = db.execute('SELECT source_hash FROM translation_revisions WHERE revision_id=?', (revision,)).fetchone()[0]
    review = {'sku':'1001', 'field_name':'name_es', 'revision_id':revision,
              'source_hash':source_hash, 'reviewed_value':'商品'}
    decision = {'sku':'1001', 'field_name':'name_es', 'owner_decision':'EDIT_AND_APPROVE' if edited else 'APPROVE',
                'target_text':'新名称' if edited else '商品', 'source_hash':source_hash,
                'parent_revision_id':revision, 'owner_note':'fixture review'}
    review_file, decision_file = tmp_path / 'review.csv', tmp_path / 'decisions.csv'
    for file, row in ((review_file, review), (decision_file, decision)):
        with file.open('w', encoding='utf-8-sig', newline='') as handle:
            writer = csv.DictWriter(handle, fieldnames=list(row))
            writer.writeheader()
            writer.writerow(row)
    result = apply_owner_decisions_csv(registry, review_file, decision_file, actor='human:fixture', approval_manager=manager)
    assert result['recovery_task']['status'] == 'COMMITTED'
    assert result['actions'][0]['status'] == ('APPROVED_EDIT' if edited else 'APPROVED_EXISTING')
    task = BatchStagingManager(manager.root / 'registry_tasks').read(result['recovery_task']['task_id'])
    import json
    payload = json.loads((task.directory / 'payload.json').read_text(encoding='utf8'))
    for key, file in (('review_sha256', review_file), ('decisions_sha256', decision_file)):
        from action_tracker.operations.batch_staging import attachment_filename
        assert (task.directory / attachment_filename(payload['task_evidence'][key])).read_bytes() == file.read_bytes()
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
                             BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(Path(restored['target'])) as db:
        row = db.execute('SELECT target_text,review_status FROM translation_revisions WHERE revision_id=?',
                         (result['actions'][0]['revision_id'],)).fetchone()
        assert tuple(row) == (decision['target_text'], 'APPROVED')
    again = apply_owner_decisions_csv(registry, review_file, decision_file, actor='human:fixture', approval_manager=manager)
    assert again['actions'][0]['status'] == 'ALREADY_APPROVED'
    registry.close()


@pytest.mark.parametrize('kind', ['current', 'historical'])
def test_delegated_approval_escrows_evidence_and_restores(tmp_path, kind):
    from test_current_delegated_approval import current_fixture
    from test_historical_delegated_approval import fixture
    path, registry, _, revision, grant = (current_fixture if kind == 'current' else fixture)(tmp_path)
    registry.close()
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        initialize_storage_ledger(db)
    manager = BackupManager(path, tmp_path / 'archive', reserve_bytes=0)
    manager.run(date(2026, 12, 8))
    result = module.apply_approval_task(manager, 'delegated-task', [revision], actor=grant['actor'],
                                        delegated_grant=grant)
    assert result['status'] == 'COMMITTED'
    proof = Path(grant['reviews'][revision]['evidence_ref'])
    proof.rename(proof.with_suffix('.offline'))
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
                             BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(Path(restored['target'])) as db:
        row = db.execute('SELECT review_status,approved_by FROM translation_revisions WHERE revision_id=?', (revision,)).fetchone()
        assert tuple(row) == ('APPROVED', grant['actor'])


def test_delegated_approval_does_not_accept_expired_or_unreviewed_grant(tmp_path):
    from test_current_delegated_approval import current_fixture
    path, registry, _, revision, grant = current_fixture(tmp_path)
    registry.close()
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        initialize_storage_ledger(db)
    manager = BackupManager(path, tmp_path / 'archive', reserve_bytes=0)
    manager.run(date(2026, 12, 8))
    grant['expires_at'] = '2000-01-01T00:00:00+00:00'
    with pytest.raises(PermissionError, match='EXPIRED'):
        module.apply_approval_task(manager, 'expired-task', [revision], actor=grant['actor'], delegated_grant=grant)
    with connect(path) as db:
        assert db.execute('SELECT review_status FROM translation_revisions WHERE revision_id=?', (revision,)).fetchone()[0] == 'PENDING'


def test_delegated_freshness_and_approval_are_one_resumable_task(tmp_path):
    from test_current_delegated_approval import current_fixture
    path, registry, _, revision, grant = current_fixture(tmp_path)
    registry.close()
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        initialize_storage_ledger(db)
    manager = BackupManager(path, tmp_path / 'archive', reserve_bytes=0)
    manager.run(date(2026, 12, 8))
    with connect(path) as db:
        db.execute("UPDATE translation_units SET freshness_status='STALE' WHERE current_revision_id=?", (revision,))
    result = module.apply_approval_task(manager, 'delegated-fresh', [revision], actor=grant['actor'],
        delegated_grant=grant, refresh_delegated_freshness=True)
    assert result['status'] == 'COMMITTED'
    resumed = module.resume_delegated_approval_task(manager, 'delegated-fresh', [revision],
        actor=grant['actor'], grant=grant, refresh_freshness=True)
    assert resumed['status'] == 'ALREADY_COMMITTED'
    recovery = BatchRecovery(BackupRestoreManager(manager, tmp_path / 'restore'),
                             BatchStagingManager(manager.root / 'batches'), experimental_daily_replay=True)
    restored = recovery.restore_and_replay('candidate.sqlite3')
    with connect(Path(restored['target'])) as db:
        assert tuple(db.execute('SELECT freshness_status,status FROM translation_units WHERE current_revision_id=?', (revision,)).fetchone()) == ('FRESH','APPROVED')
        assert db.execute("SELECT COUNT(*) FROM translation_revision_events WHERE revision_id=? AND event_type='OWNER_DELEGATED_FRESHNESS_REBOUND'", (revision,)).fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM translation_revision_events WHERE revision_id=? AND event_type='OWNER_DELEGATED_APPROVED'", (revision,)).fetchone()[0] == 1


def test_configured_delegated_task_reuses_exact_scope_and_rejects_changes(tmp_path):
    from test_current_delegated_approval import current_fixture
    path, registry, _, revision, grant = current_fixture(tmp_path)
    registry.close()
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        initialize_storage_ledger(db)
    manager = BackupManager(path, tmp_path / 'archive', reserve_bytes=0)
    manager.run(date(2026, 12, 8))
    cfg = {'sqlite_backup_v1':{'enabled':True, 'source_db':str(path), 'archive_root':str(manager.root),
                               'exact_daily_replay':True}}
    args = {'actor':grant['actor'], 'grant':grant, 'refresh_freshness':True}
    assert module.run_configured_delegated_task(cfg, path, 'delegate', [revision], **args)['status'] == 'COMMITTED'
    assert module.run_configured_delegated_task(cfg, path, 'delegate', [revision], **args)['status'] == 'ALREADY_COMMITTED'
    changed = {**grant, 'authorization_ref':'different'}
    with pytest.raises(StorageError, match='RESUME_SCOPE_CHANGED'):
        module.run_configured_delegated_task(cfg, path, 'delegate', [revision], actor=grant['actor'],
                                             grant=changed, refresh_freshness=True)


def test_current_review_resume_requires_exact_review_and_scope():
    from scripts.run_current_localization_review import prior_grant_revisions
    from action_tracker.localization.hashes import value_hash
    scope = {'authorization_ref':'ref', 'authorization_text':'explicit', 'collection_run_id':'run',
             'business_date':'2026-12-11', 'current_skus':['1001']}
    review = {'sku':'1001', 'field':'name', 'source_hash':'source', 'target':'商品'}
    grant = {**scope, 'reviews':{'revision-1':{'sku':'1001', 'field':'name', 'source_hash':'source',
              'target_hash':value_hash('商品'), 'evidence_sha256':'evidence'}}}
    assert prior_grant_revisions([(review,{})], scope, grant, 'evidence') == ['revision-1']
    with pytest.raises(ValueError, match='GRANT_CHANGED'):
        prior_grant_revisions([({**review,'target':'其他'}, {})], scope, grant, 'evidence')
    with pytest.raises(ValueError, match='GRANT_CHANGED'):
        prior_grant_revisions([(review,{})], {**scope,'current_skus':['9999']}, grant, 'evidence')
    with pytest.raises(ValueError, match='GRANT_CHANGED'):
        prior_grant_revisions([(review,{}), (review,{})], scope, grant, 'evidence')
