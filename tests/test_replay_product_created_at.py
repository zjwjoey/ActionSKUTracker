"""CI_SAFE: product insertion must not depend on the wall clock during replay."""
import sqlite3
from datetime import date
from pathlib import Path
import json
import pytest

from action_tracker.database.production import CommitBundle, ProductionWriter
from action_tracker.database.schema import migrate_v2
from action_tracker.database.connection import connect
from action_tracker.database.storage_ledger import initialize_storage_ledger
from action_tracker.operations.backup_manager import BackupManager
from action_tracker.operations.backup_restore import BackupRestoreManager,critical_fingerprints
from action_tracker.operations.batch_recovery import BatchRecovery
from action_tracker.operations.batch_staging import BatchStagingManager
from action_tracker.operations.storage_foundation import StorageError


def test_new_product_creation_time_uses_batch_timestamp_and_existing_time_is_preserved(tmp_path):
    path=tmp_path/'candidate.sqlite3'
    migrate_v2(path, role='PRIMARY')
    with sqlite3.connect(path) as db:
        row={'sku':'1001','canonical_id':'c1','name_es':'producto','status':'CURRENT'}
        ProductionWriter._upsert_products(db,[row],'commit-1','2026-12-11T04:29:36.757998+00:00')
        assert db.execute('select created_at from products where official_sku=?',('1001',)).fetchone()[0]=='2026-12-11 04:29:36'
        ProductionWriter._upsert_products(db,[row],'commit-2','2026-12-12T05:30:00+00:00')
        assert db.execute('select created_at from products where official_sku=?',('1001',)).fetchone()[0]=='2026-12-11 04:29:36'


def test_daily_replay_refuses_success_without_registry_evidence(tmp_path):
    path=tmp_path/'primary.sqlite3'
    writer=ProductionWriter(path,role='PRIMARY')
    baseline=writer.commit(CommitBundle(run_id='base',observation_date='2026-12-10',qa_state='PASS',
        current_products=({'sku':'1001','canonical_id':'c1','status':'CURRENT'},)))
    with connect(path) as db:
        db.execute('BEGIN IMMEDIATE');initialize_storage_ledger(db)
    manager=BackupManager(path,tmp_path/'archive',reserve_bytes=0)
    manager.run(date(2026,12,10))
    staging=BatchStagingManager(manager.root/'batches')
    current=ProductionWriter(path,role='PRIMARY',staging=staging).commit(CommitBundle(
        run_id='new-product',observation_date='2026-12-11',qa_state='PASS',base_commit_id=baseline,
        current_products=({'sku':'1002','canonical_id':'c2','status':'CURRENT','detail_status':'PENDING'},),
        review_rows=({'sku':'1002','issue_type':'CHECK','evidence':'test'},)))
    staged=staging.read('new-product')
    assert json.loads((staged.directory/'payload.json').read_text(encoding='utf8'))['recovery_format']==2
    with pytest.raises(StorageError,match='RECOVERY_DAILY_REGISTRY_EVIDENCE_INCOMPLETE'):
        BatchRecovery(BackupRestoreManager(manager,tmp_path/'restore'),staging).restore_and_replay('candidate.sqlite3')
    assert not (tmp_path/'restore'/'candidate.sqlite3').exists()


def test_legacy_bundle_is_blocked_before_replay(tmp_path):
    folder=tmp_path/'legacy';folder.mkdir()
    (folder/'payload.json').write_text(json.dumps({'bundle':{}}),encoding='utf8')
    with pytest.raises(StorageError,match='RECOVERY_LEGACY_BUNDLE_REQUIRES_EVIDENCE_REVIEW'):
        BatchRecovery._replay_batch(tmp_path/'candidate.sqlite3',None,folder,
                                    {'source_type':'COMMIT_BUNDLE','base_commit_id':'old'})
