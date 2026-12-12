"""CI_SAFE: recover uncovered registry rows without an entire DB copy."""
import sqlite3
import pytest

from action_tracker.database.connection import connect
from action_tracker.localization.registry.repository import LocalizationRegistry
from action_tracker.operations.registry_delta import apply_registry_delta, write_registry_delta
from action_tracker.operations.registry_state_fingerprint import registry_state_fingerprint
from action_tracker.operations.storage_foundation import StorageError


def clone(source, dest):
    with sqlite3.connect(source) as src, sqlite3.connect(dest) as dst:
        src.backup(dst)


def test_uncovered_approval_delta_restores_exact_state_and_rejects_conflicts(tmp_path):
    source = tmp_path / 'source.sqlite3'
    registry = LocalizationRegistry(source, role='PRIMARY')
    with connect(source) as db:
        db.execute("INSERT INTO products(canonical_id,official_sku,status) VALUES('c1','1001','CURRENT')")
    base, candidate, conflict = (tmp_path / name for name in ('base.sqlite3', 'candidate.sqlite3', 'conflict.sqlite3'))
    for path in (base, candidate, conflict):
        clone(source, path)
    registry.ingest_records([{'sku':'1001','name_es':'Producto'}], source_run_id='uncovered', observed_at='2026-12-11')
    with connect(source) as db:
        unit = db.execute("SELECT unit_id FROM translation_units WHERE field_name='name_es'").fetchone()[0]
    revision = registry.record_revision(unit_id=unit, target_text='商品', provider='fixture', model='fixture',
        request_hash='r', response_hash='s', qa_status='PASS', review_status='HUMAN_REVIEWED')
    assert registry.approve_revision(revision, actor='human:fixture')
    registry.close()
    artifact = tmp_path / 'registry-delta.jsonl'
    with connect(base) as before, connect(source) as after:
        before.execute('BEGIN')
        after.execute('BEGIN')
        meta = write_registry_delta(before, after, artifact, max_bytes=1024*1024)
    assert meta['changed_rows'] >= 4 and meta['size_bytes'] < source.stat().st_size
    with connect(candidate) as db:
        db.execute('BEGIN IMMEDIATE')
        result = apply_registry_delta(db, artifact, expected_sha256=meta['sha256'])
        assert result['applied'] == meta['changed_rows']
        assert registry_state_fingerprint(db) == meta['target']
    other = LocalizationRegistry(conflict, role='PRIMARY')
    other.ingest_records([{'sku':'1001','name_es':'Different'}], source_run_id='other', observed_at='2026-12-11')
    other.close()
    with connect(conflict) as db:
        db.execute('BEGIN IMMEDIATE')
        before = registry_state_fingerprint(db)
        with pytest.raises(StorageError, match='REGISTRY_DELTA_ROW_CONFLICT'):
            apply_registry_delta(db, artifact, expected_sha256=meta['sha256'])
        assert registry_state_fingerprint(db) == before
        db.rollback()
        assert registry_state_fingerprint(db) == before
    artifact.write_bytes(artifact.read_bytes() + b'corrupt')
    with connect(candidate) as db:
        db.execute('BEGIN IMMEDIATE')
        with pytest.raises(StorageError, match='REGISTRY_DELTA_HASH_MISMATCH'):
            apply_registry_delta(db, artifact, expected_sha256=meta['sha256'])
        db.rollback()


def test_delta_never_overwrites_existing_file_and_enforces_size(tmp_path):
    path = tmp_path / 'source.sqlite3'
    registry = LocalizationRegistry(path, role='PRIMARY')
    registry.close()
    artifact = tmp_path / 'occupied.jsonl'
    artifact.write_bytes(b'keep')
    with connect(path) as base, connect(path) as current:
        base.execute('BEGIN')
        current.execute('BEGIN')
        with pytest.raises(FileExistsError):
            write_registry_delta(base, current, artifact, max_bytes=1024*1024)
        assert artifact.read_bytes() == b'keep'
        with pytest.raises(StorageError, match='REGISTRY_DELTA_SIZE_LIMIT'):
            write_registry_delta(base, current, tmp_path / 'too-small.jsonl', max_bytes=1)
        assert not (tmp_path / 'too-small.jsonl').exists()


def test_delta_handles_changed_and_removed_rows_and_is_idempotent(tmp_path):
    source = tmp_path / 'source.sqlite3'
    registry = LocalizationRegistry(source, role='PRIMARY')
    with connect(source) as db:
        db.execute("INSERT INTO products(canonical_id,official_sku,status) VALUES('c1','1001','CURRENT')")
    registry.ingest_records([{'sku':'1001','name_es':'Producto','spec_es':'100 ml'}],
                            source_run_id='old', observed_at='2026-12-10')
    base, candidate = tmp_path / 'base.sqlite3', tmp_path / 'candidate.sqlite3'
    clone(source, base)
    clone(source, candidate)
    registry.ingest_records([{'sku':'1001','name_es':'Producto','spec_es':'200 ml'}],
                            source_run_id='new', observed_at='2026-12-11')
    registry.close()
    with connect(source) as db:
        db.execute("DELETE FROM translation_queue WHERE run_id='old'")
    artifact = tmp_path / 'delta.jsonl'
    with connect(base) as before, connect(source) as after:
        before.execute('BEGIN')
        after.execute('BEGIN')
        meta = write_registry_delta(before, after, artifact, max_bytes=1024*1024)
    with connect(candidate) as db:
        db.execute('BEGIN IMMEDIATE')
        apply_registry_delta(db, artifact, expected_sha256=meta['sha256'])
        assert registry_state_fingerprint(db) == meta['target']
        repeated = apply_registry_delta(db, artifact, expected_sha256=meta['sha256'])
        assert repeated['applied'] == 0 and repeated['already_present'] == meta['changed_rows']
