import sqlite3

import pytest

from action_tracker.operations.storage_v5_changes import (
    Capture, ChangeError, decode, encode, replay_deltas,
)


def connect():
    db = sqlite3.connect(":memory:")
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA recursive_triggers=ON")
    db.executescript("""
        CREATE TABLE parent(id INTEGER PRIMARY KEY AUTOINCREMENT, body);
        CREATE TABLE child(k TEXT, part TEXT, parent_id INTEGER REFERENCES parent(id)
          ON UPDATE CASCADE ON DELETE CASCADE, PRIMARY KEY(k, part)) WITHOUT ROWID;
        CREATE TABLE note(payload BLOB, sound REAL, label TEXT, generated TEXT
          GENERATED ALWAYS AS (label || '!') STORED);
        CREATE TRIGGER parent_history AFTER UPDATE OF body ON parent BEGIN
          UPDATE note SET label=NEW.body WHERE rowid=5;
        END;
        INSERT INTO parent VALUES(1, 'base');
        INSERT INTO child VALUES('x', 'a', 1);
        INSERT INTO note(rowid,payload,sound,label) VALUES(5,x'00ff', -1.25,'original');
    """)
    return db


def dump(db):
    cols = {
        "parent": "rowid,id,body", "child": "*", "note": "rowid,*",
        "sqlite_sequence": "rowid,*",
    }
    return {name: db.execute(f"SELECT {cols[name]} FROM {name}").fetchall() for name in cols}


def replay_connection(db):
    db.execute("PRAGMA foreign_keys=OFF")
    db.setconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER, False)
    db.execute("BEGIN IMMEDIATE")


def test_typed_codec():
    values = (None, -(2**63), 1, 1.0, -0.0, float("inf"), b"\x00\xff", "原文\x00中")
    assert encode(decode(encode(values))) == encode(values)
    with pytest.raises(ChangeError):
        decode([["i", "01"]])


def test_forward_reverse_captures_cascades_primary_key_changes_and_allocator():
    with connect() as business, connect() as restored:
        before = dump(business)
        business.execute("BEGIN IMMEDIATE")
        capture = Capture(business)
        business.execute("UPDATE parent SET id=8, body='new' WHERE id=1")
        business.execute("UPDATE parent SET body='again' WHERE id=8")
        business.execute("INSERT INTO parent(body) VALUES('inserted')")
        business.execute("UPDATE note SET rowid=9, payload=?, sound=NULL WHERE rowid=5", (b"\xfe\x12",))
        business.execute("UPDATE child SET part='b' WHERE k='x'")
        business.execute("DELETE FROM parent WHERE id=8")
        changes = capture.finish()
        business.commit()
        after = dump(business)
        assert "sqlite_sequence" in {record["table"] for record in changes}
        replay_connection(restored)
        replay_deltas(restored, changes)
        assert restored.execute("PRAGMA foreign_key_check").fetchall() == []
        restored.commit()
        assert dump(restored) == after
        replay_connection(restored)
        replay_deltas(restored, changes, reverse=True)
        assert restored.execute("PRAGMA foreign_key_check").fetchall() == []
        restored.commit()
        assert dump(restored) == before


def test_before_image_mismatch_and_schema_change_are_rejected():
    with connect() as business, connect() as restored:
        business.execute("BEGIN IMMEDIATE")
        capture = Capture(business)
        business.execute("UPDATE note SET label='changed' WHERE rowid=5")
        changes = capture.finish()
        restored.execute("UPDATE note SET label='drift' WHERE rowid=5")
        restored.commit()
        replay_connection(restored)
        with pytest.raises(ChangeError, match="BEFORE_IMAGE_MISMATCH"):
            replay_deltas(restored, changes)
        restored.rollback()
        business.execute("CREATE INDEX must_rotate ON note(label)")
        with pytest.raises(ChangeError, match="SCHEMA_CHANGE_REQUIRES_NEW_EPOCH"):
            capture.finish()
        business.rollback()


def test_after_image_inconsistent_with_generated_column_rolls_back():
    from action_tracker.operations.storage_v5_changes import Delta, table_layout

    with connect() as business, connect() as restored:
        baseline = dump(restored)
        business.execute("BEGIN IMMEDIATE")
        capture = Capture(business)
        business.execute("UPDATE note SET label='changed' WHERE rowid=5")
        record, = capture.finish()
        layout = table_layout(business)["note"]
        delta = Delta.from_record(record, layout)
        broken = list(delta.after)
        broken[layout.observed.index("generated")] = "cannot be generated"
        validly_encoded = Delta("note", delta.before, tuple(broken)).to_record(layout)
        replay_connection(restored)
        with pytest.raises(ChangeError, match="AFTER_IMAGE_MISMATCH"):
            replay_deltas(restored, [validly_encoded])
        restored.rollback()
        assert dump(restored) == baseline
