"""CI_SAFE: replay identifiers must preserve approved registry lineage."""
import sqlite3
import pytest

from action_tracker.database.connection import connect
from action_tracker.localization.registry.repository import LocalizationRegistry
from action_tracker.localization.contracts import source_hash


def test_registry_replay_matches_approved_lineage_and_queue(tmp_path):
    baseline = tmp_path / "baseline.sqlite3"
    registry = LocalizationRegistry(baseline)
    with connect(baseline) as db:
        db.execute("INSERT INTO products(canonical_id,official_sku,status) VALUES('c1','123456','ACTIVE')")
    original = {"sku": "123456", "name_es": "Producto", "spec_es": "100 ml"}
    registry.ingest_records([original], source_run_id="old", observed_at="2026-12-10")
    with connect(baseline) as db:
        unit = db.execute("SELECT unit_id FROM translation_units WHERE field_name='name_es'").fetchone()[0]
    revision = registry.record_revision(unit_id=unit, target_text="商品", provider="fixture", model="fixture",
        request_hash="r", response_hash="s", qa_status="PASS", review_status="HUMAN_REVIEWED")
    assert registry.approve_revision(revision, actor="human:fixture")
    registry.close()
    paths = [tmp_path / "first.sqlite3", tmp_path / "replayed.sqlite3"]
    for index, path in enumerate(paths):
        with sqlite3.connect(baseline) as source, sqlite3.connect(path) as target:
            source.backup(target)
        current = LocalizationRegistry(path)
        if index:
            # Simulate interruption after the source transaction but before
            # the separate queue transaction, then resume the same batch.
            fields = {"name_es": "Producto", "cat1_es": None, "cat2_es": None,
                      "spec_es": "200 ml", "desc_es": None, "details_es": None}
            current.register_source("123456", fields, source_hash(fields), observed_at="2026-12-11",
                source_run_id="new", replay_timestamp="2026-12-11T04:29:36+00:00")
        current.ingest_records([{**original, "spec_es": "200 ml"}], source_run_id="new",
            observed_at="2026-12-11", replay_timestamp="2026-12-11T04:29:36+00:00")
        current.ingest_records([{**original, "spec_es": "200 ml"}], source_run_id="new",
            observed_at="2026-12-11", replay_timestamp="2026-12-11T04:29:36+00:00")
        current.close()
    tables = ("translation_source_versions", "translation_units", "translation_revisions",
              "translation_revision_events", "translation_queue")
    with sqlite3.connect(paths[0]) as first, sqlite3.connect(paths[1]) as replayed:
        for table in tables:
            assert first.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall() == replayed.execute(
                f"SELECT * FROM {table} ORDER BY 1").fetchall(), table
        assert first.execute("SELECT COUNT(*) FROM translation_revision_events WHERE event_type='REUSED'").fetchone()[0] == 1
        assert first.execute("SELECT COUNT(*) FROM translation_revisions WHERE parent_revision_id=?", (revision,)).fetchone()[0] == 1


def test_replay_requires_timezone_bound_timestamp(tmp_path):
    registry = LocalizationRegistry(tmp_path / "registry.sqlite3")
    with pytest.raises(ValueError, match="REGISTRY_REPLAY_TIMESTAMP_INVALID"):
        registry.ingest_records([], source_run_id="run", observed_at="2026-12-11",
                                replay_timestamp="2026-12-11T12:00:00")
    registry.close()


def test_registry_ingest_can_roll_back_as_one_transaction(tmp_path):
    path = tmp_path / "registry.sqlite3"
    registry = LocalizationRegistry(path)
    with connect(path) as db:
        db.execute("INSERT INTO products(canonical_id,official_sku,status) VALUES('c1','123456','ACTIVE')")
    with connect(path) as db:
        with pytest.raises(ValueError, match="REGISTRY_ACTIVE_TRANSACTION_REQUIRED"):
            registry.ingest_records([], source_run_id="run", observed_at="2026-12-11", transaction=db)
        db.execute("BEGIN IMMEDIATE")
        registry.ingest_records([{"sku": "123456", "name_es": "Producto"}], source_run_id="run",
            observed_at="2026-12-11", replay_timestamp="2026-12-11T04:29:36+00:00", transaction=db)
        assert db.execute("SELECT COUNT(*) FROM translation_queue").fetchone()[0] == 1
        db.rollback()
        for table in ("translation_source_versions", "translation_units", "translation_queue"):
            assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    with pytest.raises(sqlite3.IntegrityError):
        with connect(path) as db:
            db.execute("BEGIN IMMEDIATE")
            registry.ingest_records([{"sku": "123456", "name_es": "Producto"},
                                     {"sku": "999999", "name_es": "Missing"}],
                source_run_id="run", observed_at="2026-12-11",
                replay_timestamp="2026-12-11T04:29:36+00:00", transaction=db)
    with connect(path) as db:
        for table in ("translation_source_versions", "translation_units", "translation_queue"):
            assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    other = tmp_path / "other.sqlite3"
    with connect(other) as db:
        db.execute("BEGIN IMMEDIATE")
        with pytest.raises(ValueError, match="REGISTRY_TRANSACTION_DATABASE_MISMATCH"):
            registry.ingest_records([], source_run_id="run", observed_at="2026-12-11", transaction=db)
        db.rollback()
    registry.close()
