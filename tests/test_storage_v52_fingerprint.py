from contextlib import closing
import sqlite3

import pytest

from action_tracker.operations.storage_lifecycle import create_candidate
from action_tracker.operations.storage_v5_epoch import Epoch, RecoveryError
from action_tracker.operations.storage_v52_fingerprint import fingerprints_v2

TABLES = ("products", "localization_fields", "price_history", "lifecycle_state",
          "source_records", "translation_approval_audit", "product_fact_versions",
          "run_evidence", "translation_units", "commit_batches")


def test_fingerprint_detects_mutations_in_every_persistent_table(tmp_path):
    scope = tmp_path / "lab"
    create_candidate(scope, protected_roots=[])
    workspace = scope / "task-a"
    workspace.mkdir()
    epoch = Epoch(scope, workspace)
    with closing(sqlite3.connect(epoch.database)) as db, db:
        for name in TABLES[:-1]:
            db.execute(f"CREATE TABLE {name}(id TEXT PRIMARY KEY, value BLOB, score REAL, extra TEXT)")
            db.execute(f"INSERT INTO {name} VALUES('a', x'00ff', 0.75, NULL)")
        db.execute("CREATE TABLE commit_batches(commit_id TEXT PRIMARY KEY, committed_at TEXT, status TEXT, audit TEXT)")
        db.execute("INSERT INTO commit_batches VALUES('base','2026-01-01','COMMITTED', NULL)")
        db.execute("CREATE TABLE new_extension(field TEXT)")
        db.execute("INSERT INTO new_extension VALUES('你好')")
    epoch.initialize(database_id="fingerprint-fixture")
    with closing(sqlite3.connect(epoch.database)) as db:
        baseline = fingerprints_v2(db)
        assert baseline["tables"]["new_extension"]["identity"]["kind"] == "CAPTURED_ROWID"
        assert baseline["tables"]["storage_v5_recovery_head"]["table_category"] == "RECOVERY_CONTROL"
        assert baseline["tables"]["sqlite_schema"]["included"] is False
        for name in TABLES:
            field = "audit" if name == "commit_batches" else "value"
            db.execute(f"UPDATE {name} SET {field}='updated'")
            changed = fingerprints_v2(db)
            assert [key for key in baseline["tables"] if changed["tables"][key] != baseline["tables"][key]] == [name]
            db.rollback()
        assert fingerprints_v2(db) == baseline


def test_fingerprint_refuses_persistent_table_with_shadowed_rowids(tmp_path):
    scope = tmp_path / "lab"
    create_candidate(scope, protected_roots=[])
    workspace = scope / "task-a"
    workspace.mkdir()
    epoch = Epoch(scope, workspace)
    with closing(sqlite3.connect(epoch.database)) as db, db:
        db.execute("CREATE TABLE obscure(rowid TEXT, _rowid_ TEXT, oid TEXT)")
    epoch.initialize(database_id="fingerprint-fixture")
    with closing(sqlite3.connect(epoch.database)) as db:
        with pytest.raises(RecoveryError, match="V52_FINGERPRINT_STABLE_IDENTITY_MISSING"):
            fingerprints_v2(db)
