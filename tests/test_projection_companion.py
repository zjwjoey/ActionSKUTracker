"""CI_SAFE: preserve exact external projections before database rotation."""
import hashlib
from pathlib import Path

import pytest

from action_tracker.operations import projection_companion as module
from action_tracker.operations.storage_foundation import StorageError


@pytest.fixture
def setup(tmp_path, monkeypatch):
    files = {name: tmp_path / (name + '.xlsx' if name == 'master' else name + '.csv')
             for name in ('master', 'known', 'offline')}
    for name, path in files.items(): path.write_bytes(('test-' + name).encode())
    backup = {'backup_id':'20261211_' + 'a' * 32,'database_id':'database-1',
              'latest_commit_id':'commit-1','file_sha256':'b'*64}
    checks = {name:{'expected':hashlib.sha256(path.read_bytes()).hexdigest()} for name,path in files.items()}
    audit = {'status':'PASS','identity':{'commit_id':'commit-1','metadata':{'database_id':'database-1'}},
             'export_sync':{'commit_id':'commit-1'},'projections':checks}
    monkeypatch.setattr(module,'projection_audit',lambda *_: audit)
    return module.ProjectionCompanion(tmp_path/'db',tmp_path/'archive',files), backup, files, audit


def test_companion_preserves_exact_files_and_reuses_verified_copy(setup):
    companion, backup, files, _ = setup
    manifest=companion(backup)
    assert manifest['commit_id']=='commit-1'
    for name, source in files.items():
        entry=manifest['files'][name]
        assert (companion.root/backup['backup_id']/entry['name']).read_bytes()==source.read_bytes()
    assert companion(backup)==manifest


def test_companion_detects_changed_copy(setup):
    companion, backup, _, _ = setup
    manifest=companion(backup)
    (companion.root/backup['backup_id']/manifest['files']['master']['name']).write_bytes(b'changed')
    with pytest.raises(StorageError,match='PROJECTION_COMPANION_INVALID'):
        companion(backup)


def test_companion_rejects_different_commit(setup):
    companion, backup, _, audit=setup
    audit['identity']['commit_id']='different'
    with pytest.raises(StorageError,match='PROJECTION_NOT_SYNCED_TO_BACKUP'):
        companion(backup)


def test_companion_rejects_projection_change_while_copying(setup,monkeypatch):
    companion, backup, _, audit=setup
    calls=iter([audit,{**audit,'export_sync':{'commit_id':'changed'}}])
    monkeypatch.setattr(module,'projection_audit',lambda *_: next(calls))
    with pytest.raises(StorageError,match='PROJECTION_SOURCE_CHANGED'):
        companion(backup)
    assert not (companion.root/backup['backup_id']).exists()
