from pathlib import Path

import pytest

from action_tracker.database.production import CommitBundle, ProductionDatabaseError, ProductionWriter, import_legacy_baseline_v2
from action_tracker.database.connection import connect
from action_tracker.services.hashing import localization_field_source_hash


def test_legacy_baseline_writer_is_blocked_in_sqlite_primary(tmp_path: Path):
    from action_tracker.baseline import build_baseline

    with pytest.raises(RuntimeError, match="LEGACY_STATE_WRITER_BLOCKED_SQLITE_PRIMARY"):
        build_baseline({"storage": {"mode": "SQLITE_PRIMARY"}, "paths": {"state": tmp_path / "state", "master": tmp_path / "master.xlsx"}})


def _bundle(run_id="run-1", base=None):
    return CommitBundle(
        run_id=run_id,
        observation_date="2026-08-30",
        qa_state="PASS",
        base_commit_id=base,
        current_products=({"sku": "1001", "name_es": "Producto", "current_price": 2.5},),
        localization_updates=({"sku": "1001", "language": "zh", "name": "商品"},),
        lifecycle_updates=({"sku": "1001", "current_status": "ACTIVE", "last_run_id": run_id},),
        observations=({"run_id": run_id, "sku": "1001", "observation_date": "2026-08-30", "presence_state": "PRESENT", "observation_complete": True, "absence_capable": True},),
    )


def test_v2_commit_is_atomic_and_idempotent(tmp_path: Path):
    db = tmp_path / "action.db"
    writer = ProductionWriter(db)
    bundle = _bundle()
    commit_id = writer.commit(bundle)
    assert writer.commit(bundle) == commit_id
    with connect(db) as conn:
        assert conn.execute("select count(*) from commit_batches").fetchone()[0] == 1
        assert conn.execute("select count(*) from products").fetchone()[0] == 1
        assert conn.execute("select count(*) from observations").fetchone()[0] == 1
        assert conn.execute("select value from schema_metadata where key='schema_version'").fetchone()[0] == "2.0.0"


def test_writer_binds_zh_field_provenance_to_spanish_source_not_target(tmp_path: Path):
    db = tmp_path / "action.db"
    bundle = CommitBundle(
        run_id="source-bound-localization",
        observation_date="2026-09-22",
        qa_state="PASS",
        current_products=({"sku": "1001", "name_es": "Producto", "current_price": 2.5},),
        localization_updates=(
            {"sku": "1001", "language": "es", "name": "Producto", "cat1": "Hogar",
             "cat2": "Cajas", "spec": "2 unidades", "description": "Caja útil",
             "details": "Número del artículo: 1001"},
            {"sku": "1001", "language": "zh", "name": "商品", "review_status": "APPROVED",
             "freshness_status": "CURRENT"},
        ),
        lifecycle_updates=({"sku": "1001", "current_status": "ACTIVE", "last_run_id": "source-bound-localization"},),
        observations=({"run_id": "source-bound-localization", "sku": "1001", "observation_date": "2026-09-22",
                       "presence_state": "PRESENT", "observation_complete": True, "absence_capable": True},),
    )
    ProductionWriter(db).commit(bundle)
    expected = localization_field_source_hash({"name_es": "Producto"}, "name")
    target_hash = localization_field_source_hash({"name_es": "商品"}, "name")
    with connect(db) as conn:
        actual = conn.execute(
            "SELECT source_hash FROM localization_field_provenance "
            "WHERE official_sku='1001' AND language='zh' AND field_name='name'"
        ).fetchone()[0]
    assert actual == expected
    assert actual != target_hash


def test_base_commit_gate_rejects_stale_writer(tmp_path: Path):
    db = tmp_path / "action.db"
    writer = ProductionWriter(db)
    first = writer.commit(_bundle())
    with pytest.raises(ProductionDatabaseError, match="BASELINE_CHANGED"):
        writer.commit(_bundle("run-2", base="wrong"))
    with connect(db) as conn:
        assert conn.execute("select count(*) from commit_batches").fetchone()[0] == 1
        assert conn.execute("select status from export_sync where commit_id=?", (first,)).fetchone()[0] == "PENDING"


def test_non_pass_bundle_does_not_write(tmp_path: Path):
    db = tmp_path / "action.db"
    writer = ProductionWriter(db)
    bad = _bundle()
    object.__setattr__(bad, "qa_state", "FAIL")
    with pytest.raises(ProductionDatabaseError, match="QA_NOT_PASS"):
        writer.commit(bad)
    with connect(db) as conn:
        assert conn.execute("select count(*) from commit_batches").fetchone()[0] == 0


@pytest.mark.parametrize("method", [
    "_insert_run", "_upsert_products", "_upsert_localizations", "_insert_observations",
    "_upsert_lifecycle", "_insert_prices", "_insert_events", "_insert_reviews",
    "_validate_transaction",
])
def test_transaction_fault_injection_rolls_back_every_stage(tmp_path: Path, monkeypatch, method: str):
    db = tmp_path / f"{method[1:]}.db"
    bundle = _bundle()
    object.__setattr__(bundle, "price_events", ({"sku": "1001", "canonical_id": "ACT0001001",
                                                   "date": "2026-08-30", "new_price": 2.5,
                                                   "change_type": "INITIAL"},))
    object.__setattr__(bundle, "event_events", ({"sku": "1001", "canonical_id": "ACT0001001",
                                                   "date": "2026-08-30", "event_type": "TEST"},))
    object.__setattr__(bundle, "review_rows", ({"sku": "1001", "问题类型": "TEST"},))
    original = getattr(ProductionWriter, method)

    def fail_after(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("injected failure")

    monkeypatch.setattr(ProductionWriter, method, staticmethod(fail_after))
    with pytest.raises(RuntimeError, match="injected failure"):
        ProductionWriter(db).commit(bundle)
    with connect(db) as conn:
        for table in ("runs", "products", "product_localizations", "observations", "lifecycle_state",
                      "price_history", "event_history", "reviews", "commit_batches", "run_evidence", "export_sync"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table


def test_validate_production_database(tmp_path: Path):
    db = tmp_path / "action.db"
    ProductionWriter(db).commit(_bundle())
    from action_tracker.database.production import validate_production_database
    result = validate_production_database(db)
    assert result["integrity"] == "PASS"
    assert result["foreign_keys"] == "PASS"


def test_sqlite_backup_api_creates_integrity_checked_copy(tmp_path: Path):
    db = tmp_path / "source.db"
    backup = tmp_path / "backup" / "source.db"
    ProductionWriter(db).commit(_bundle())
    from action_tracker.database.production import backup_database
    result = backup_database(db, backup)
    assert result["integrity"] == "PASS"
    assert backup.exists()
    assert backup_database(db, backup)["sha256"] == result["sha256"]


def test_v2_uses_dedicated_reviews_table_and_events_view(tmp_path: Path):
    db = tmp_path / "action.db"
    bundle = _bundle()
    object.__setattr__(bundle, "review_rows", ({"sku": "1001", "问题类型": "DATA_INCONSISTENCY", "证据": "x", "建议动作": "核对"},))
    ProductionWriter(db).commit(bundle)
    with connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0


def test_database_boolean_parser_does_not_treat_false_text_as_true():
    from action_tracker.database.production import _to_bool
    assert _to_bool("false") is False
    assert _to_bool("0") is False
    assert _to_bool("true") is True


def test_historical_source_restore_does_not_enqueue_current_category_gap(tmp_path: Path):
    db = tmp_path / "history.db"
    writer = ProductionWriter(db)
    initial = CommitBundle(run_id="history-seed", observation_date="2026-10-09", qa_state="PASS",
        current_products=({"sku": "1001", "name_es": "Producto", "status": "HISTORICAL", "current_price": 2.5},))
    head = writer.commit(initial)
    with connect(db) as conn:
        before = tuple(conn.execute("SELECT * FROM products").fetchone())
    restore = CommitBundle(run_id="history-source-restore", observation_date="2026-10-09",
        qa_state="PASS", base_commit_id=head,
        localization_updates=({"sku": "1001", "language": "es", "name": "Producto", "cat1": "Hogar"},),
        run_record={"operation": "HISTORICAL_SOURCE_RECOVERY"})
    restored = writer.commit(restore)
    assert writer.commit(restore) == restored
    with connect(db) as conn:
        assert tuple(conn.execute("SELECT * FROM products").fetchone()) == before
        for table in ("category_backlog", "category_backlog_events", "observations", "price_history", "event_history"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def test_writer_normalizes_official_text_and_rejects_equal_original_price(tmp_path: Path):
    db = tmp_path / "action.db"
    bundle = CommitBundle(
        run_id="normalization-run",
        observation_date="2026-09-09",
        qa_state="PASS",
        current_products=({"sku": "1001", "name_es": "Producto", "current_price": 2.5, "original_price": 2.5},),
        localization_updates=({
            "sku": "1001", "language": "es", "name": "Producto", "cat1": "Hogar", "cat2": "",
            "spec": "Añadir a tus favoritos", "description": "Descripción\n<p>Texto</p>\nLeer más",
            "details": "Material:: Plástico; Número del artículo; 1001",
        },),
        lifecycle_updates=({"sku": "1001", "current_status": "ACTIVE", "last_run_id": "normalization-run"},),
        observations=({"run_id": "normalization-run", "sku": "1001", "observation_date": "2026-09-09", "presence_state": "PRESENT", "observation_complete": True, "absence_capable": True},),
    )
    ProductionWriter(db).commit(bundle)
    with connect(db) as conn:
        assert conn.execute("SELECT original_price FROM products WHERE official_sku='1001'").fetchone()[0] is None
        row = conn.execute(
            "SELECT spec,description,details,source_hash FROM product_localizations WHERE official_sku='1001' AND language='es'"
        ).fetchone()
        assert tuple(row[:3]) == (None, "Texto", "Material: Plástico; Número del artículo: 1001")
        assert row[3]
        backlog = conn.execute(
            "SELECT status,official_sku FROM category_backlog WHERE official_sku='1001'"
        ).fetchone()
        assert tuple(backlog) == ("CATEGORY_MISSING", "1001")


def test_writer_appends_raw_and_normalized_source_facts(tmp_path: Path):
    db = tmp_path / "action.db"
    bundle = _bundle("raw-facts")
    object.__setattr__(bundle, "source_fact_versions", ({
        "sku": "1001", "run_id": "raw-facts", "source_name": "detail",
        "facts": {"details": {"raw": "Material:: Plástico", "normalized": "Material: Plástico"}},
    },))
    ProductionWriter(db).commit(bundle)
    with connect(db) as conn:
        row = conn.execute(
            "SELECT raw_value,normalized_value FROM source_fact_versions WHERE official_sku='1001'"
        ).fetchone()
        assert tuple(row) == ("Material:: Plástico", "Material: Plástico")


def test_writer_aggregates_product_fact_snapshot(tmp_path: Path):
    db = tmp_path / "action.db"
    with connect(db) as conn:
        conn.executescript("""
            CREATE TABLE product_fact_versions (
                fact_id TEXT PRIMARY KEY,
                official_sku TEXT NOT NULL,
                run_id TEXT NOT NULL,
                raw_fact_json TEXT NOT NULL,
                normalized_fact_json TEXT NOT NULL,
                raw_fact_hash TEXT NOT NULL,
                normalized_fact_hash TEXT NOT NULL,
                raw_fact_available INTEGER NOT NULL,
                normalization_version TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(official_sku, run_id)
            );
        """)
    bundle = _bundle("product-facts")
    object.__setattr__(bundle, "source_fact_versions", ({
        "sku": "1001", "run_id": "product-facts", "source_name": "detail",
        "facts": {
            "name": {"raw": "Producto", "normalized": "Producto"},
            "cat1": {"raw": None, "normalized": ""},
            "cat2": {"raw": "", "normalized": ""},
            "details": {"raw": "Material:: Plástico", "normalized": "Material: Plástico"},
        },
    },))
    ProductionWriter(db).commit(bundle)
    with connect(db) as conn:
        rows = conn.execute(
            "SELECT raw_fact_json,normalized_fact_json,raw_fact_hash,normalized_fact_hash,raw_fact_available "
            "FROM product_fact_versions WHERE official_sku='1001' AND run_id='product-facts'"
        ).fetchall()
        assert len(rows) == 1
        raw_json, normalized_json, raw_hash, normalized_hash, available = rows[0]
        assert raw_json == '{"cat1":null,"cat2":"","details":"Material:: Plástico","name":"Producto"}'
        assert normalized_json == '{"cat1":"","cat2":"","details":"Material: Plástico","name":"Producto"}'
        assert raw_hash == __import__("hashlib").sha256(raw_json.encode("utf-8")).hexdigest()
        assert normalized_hash == __import__("hashlib").sha256(normalized_json.encode("utf-8")).hexdigest()
        assert available == 1


def test_legacy_baseline_rebuilds_incompatible_v1_database_atomically(tmp_path: Path):
    db = tmp_path / "legacy.db"
    master = tmp_path / "master.xlsx"
    state = tmp_path / "state"
    state.mkdir()
    # Simulate the old mirror identity; the V2 schema cannot reuse these
    # table definitions in place.
    with connect(db) as conn:
        conn.executescript("CREATE TABLE products (sku TEXT PRIMARY KEY); CREATE TABLE runs (run_id TEXT PRIMARY KEY, run_date TEXT NOT NULL);")
    master.write_bytes(b"not-used")
    # Use the existing reader fixtures indirectly by replacing the call with a
    # minimal valid workbook/state setup below.
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "01_SKU_ZH_CURRENT"
    ws.append(["Canonical_ID", "SKU", "中文品名", "当前售价 (€)"])
    ws.append(["ACT0001001", "1001", "商品", 2.5])
    es = wb.create_sheet("02_SKU_ES_CURRENT")
    es.append(["Canonical_ID", "SKU", "西班牙语品名", "当前售价 (€)"])
    es.append(["ACT0001001", "1001", "Producto", 2.5])
    wb.save(master)
    (state / "known_skus.csv").write_text("canonical_id,official_sku,first_seen_date,last_seen_date,last_status,missing_count,last_missing_date,offline_date,last_state_observation_date,ever_offline,last_run_id,updated_at\nACT0001001,1001,2026-08-29,2026-08-30,ACTIVE,0,,,,false,,2026-08-30\n", encoding="utf-8-sig")
    (state / "offline_skus.csv").write_text("canonical_id,official_sku,offline_date,last_seen_date,last_status\n", encoding="utf-8-sig")
    commit_id = import_legacy_baseline_v2(db, master_path=master, state_dir=state, observed_at="2026-08-30")
    assert commit_id
    from action_tracker.database.production import database_status
    status = database_status(db)
    assert status["metadata"]["schema_family"] == "ACTION_SQLITE_DATA"
    assert status["products"] == 1


def test_managed_daily_write_requires_stage_and_appears_in_published_backup(tmp_path):
    from datetime import date

    from action_tracker.database.integration import commit_daily_bundle
    from action_tracker.database.storage_ledger import initialize_storage_ledger
    from action_tracker.operations.backup_manager import BackupManager
    from action_tracker.operations.storage_foundation import StorageError

    path = tmp_path / "primary.db"
    writer = ProductionWriter(path, role="PRIMARY")
    initial = writer.commit(_bundle("old"))
    with connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        initialize_storage_ledger(db)
    with pytest.raises(StorageError, match="STORAGE_V1_STAGING_REQUIRED"):
        writer.commit(_bundle("managed", base=initial))

    archive = tmp_path / "archive"
    manager = BackupManager(path, archive, reserve_bytes=0)
    manager.run(date(2026, 12, 8))
    config = {"storage": {"mode": "SQLITE_PRIMARY", "db_path": path},
              "sqlite_backup_v1": {"enabled": True, "archive_root": archive, "source_db": path}}
    payload = _bundle("managed", base=initial)
    commit_id = commit_daily_bundle(config, payload)
    assert commit_daily_bundle(config, payload) == commit_id
    receipt = manager.run(date(2026, 12, 9))
    assert receipt["latest_commit_id"] == commit_id
    assert set(receipt["covered_batches"]) == {"managed"}


def test_storage_migration_requires_same_head_and_a_separately_restorable_rollback(tmp_path):
    from action_tracker.operations.storage_foundation import StorageError, verified_backup
    from action_tracker.operations.storage_migration import prepare_storage_migration

    source = tmp_path / "primary.sqlite3"
    head = ProductionWriter(source, role="PRIMARY").commit(_bundle())
    rollback = tmp_path / "rollback.sqlite3"
    verified_backup(source, rollback, run_id="migration-fixture")
    options = dict(source=source, rollback=rollback, state=tmp_path / "state",
                   scratch=tmp_path / "restore-scratch", expected_head=head)
    assert prepare_storage_migration(**options)["status"] == "PREVIEW_ONLY"
    with connect(source) as db:
        assert db.execute("SELECT 1 FROM schema_metadata WHERE key='database_id'").fetchone() is None
    with pytest.raises(StorageError, match="MIGRATION_ROLLBACK_RECEIPT_INVALID"):
        prepare_storage_migration(**{**options, "expected_head": "wrong"}, initialize=True)
    result = prepare_storage_migration(**options, initialize=True)
    assert result["status"] == "INITIALIZED"
    assert result["rollback_restore"]["status"] == "PASS"
    assert result["head"] == head
    with connect(source) as db:
        assert db.execute("SELECT value FROM schema_metadata WHERE key='database_id'").fetchone()[0] == result["database_id"]
