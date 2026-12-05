"""Typed ordered row changes for the SQLite V5 recovery experiment.

This module has no production entry point. Its caller owns the database lock,
transaction, schema and journal boundaries.
"""
from __future__ import annotations

from base64 import b64decode, b64encode
from dataclasses import dataclass
import hashlib
import json
import sqlite3
from typing import Iterable


HEAD_TABLE = "storage_v5_recovery_head"
DELTA_TABLE = "_storage_v5_delta"
Value = None | int | float | str | bytes
Row = tuple[Value, ...]


class ChangeError(RuntimeError):
    pass


def quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True,
                      allow_nan=False).encode("ascii")


def sha(value) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def encode(row: Row) -> list[list]:
    packed = []
    for value in row:
        if value is None:
            packed.append(["n"])
        elif type(value) is int:
            packed.append(["i", str(value)])
        elif type(value) is float:
            packed.append(["r", value.hex()])
        elif isinstance(value, str):
            packed.append(["t", value])
        elif isinstance(value, bytes):
            packed.append(["b", b64encode(value).decode("ascii")])
        else:
            raise ChangeError("UNSUPPORTED_SQLITE_VALUE")
    return packed


def decode(data: list[list]) -> Row:
    decoders = {"i": int, "r": float.fromhex, "t": str,
                "b": lambda value: b64decode(value, validate=True)}
    try:
        values = tuple(None if cell == ["n"] else decoders[cell[0]](cell[1]) for cell in data)
    except (KeyError, TypeError, ValueError, IndexError) as error:
        raise ChangeError("INVALID_SQLITE_VALUE_ENCODING") from error
    if encode(values) != data:
        raise ChangeError("NONCANONICAL_SQLITE_VALUE_ENCODING")
    return values


@dataclass(frozen=True)
class Table:
    name: str
    writable: tuple[str, ...]
    observed: tuple[str, ...]
    key: tuple[str, ...]

    def identity(self, row: Row) -> Row:
        return tuple(row[self.observed.index(column)] for column in self.key)


def table_layout(db: sqlite3.Connection, *, sequence: bool = False) -> dict[str, Table]:
    layouts = {}
    for _schema, name, kind, _ncol, without_rowid, _strict in db.execute("PRAGMA main.table_list"):
        if name == HEAD_TABLE or (name.startswith("sqlite_") and name != "sqlite_sequence"):
            continue
        if name == "sqlite_sequence" and not sequence:
            continue
        if kind == "view":
            continue
        if kind != "table":
            raise ChangeError(f"UNSUPPORTED_SQLITE_TABLE:{name}")
        info = list(db.execute(f"PRAGMA main.table_xinfo({quote(name)})"))
        writable = tuple(row[1] for row in info if row[6] == 0)
        observed = tuple(row[1] for row in info if row[6] in (0, 2, 3))
        if without_rowid:
            key = tuple(row[1] for row in sorted(info, key=lambda row: row[5]) if row[5])
        else:
            columns = {column.casefold() for column in observed}
            pseudo = next((k for k in ("rowid", "_rowid_", "oid") if k not in columns), None)
            if pseudo is None:
                raise ChangeError(f"ROWID_IS_SHADOWED:{name}")
            key = (pseudo,)
            writable = key + writable
            observed = key + observed
        if not key:
            raise ChangeError(f"STABLE_KEY_MISSING:{name}")
        layouts[name] = Table(name, writable, observed, key)
    return layouts


def schema_hash(db: sqlite3.Connection, *, exclude_recovery_head: bool = False) -> str:
    objects = db.execute(
        "SELECT type,name,tbl_name,sql FROM main.sqlite_schema "
        "WHERE sql IS NOT NULL ORDER BY type,name"
    )
    return sha([
        list(row) for row in objects
        if not (exclude_recovery_head and row[0] == "table" and row[1] == HEAD_TABLE)
    ])


def sql_image(alias: str, columns: tuple[str, ...]) -> str:
    marks = []
    for start in range(0, len(columns), 48):
        args = ",".join(f"{alias}.{quote(column)}" for column in columns[start:start + 48])
        marks.append(f"json(v5_pack({args}))")
    return "json_array(" + ",".join(marks) + ")"


def parse_image(encoded: str | None) -> Row | None:
    if encoded is None:
        return None
    groups = json.loads(encoded)
    return decode([cell for group in groups for cell in group])


@dataclass(frozen=True)
class Delta:
    table: str
    before: Row | None
    after: Row | None

    def to_record(self, layout: Table) -> dict:
        old = encode(self.before) if self.before is not None else None
        new = encode(self.after) if self.after is not None else None
        return {
            "table": self.table,
            "before": old, "after": new,
            "before_key": encode(layout.identity(self.before)) if self.before is not None else None,
            "after_key": encode(layout.identity(self.after)) if self.after is not None else None,
            "before_sha256": sha(old), "after_sha256": sha(new),
        }

    @classmethod
    def from_record(cls, data: dict, layout: Table) -> Delta:
        if data.get("table") != layout.name:
            raise ChangeError("DELTA_LAYOUT_MISMATCH")
        previous = decode(data["before"]) if data.get("before") is not None else None
        current = decode(data["after"]) if data.get("after") is not None else None
        for row in (previous, current):
            if row is not None and len(row) != len(layout.observed):
                raise ChangeError("DELTA_IMAGE_WIDTH_MISMATCH")
        delta = cls(layout.name, previous, current)
        if (previous is None and current is None) or data != delta.to_record(layout):
            raise ChangeError("DELTA_IMAGE_OR_KEY_HASH_MISMATCH")
        return delta


class Capture:
    """Install TEMP triggers on the dedicated write connection for one transaction."""

    def __init__(self, db: sqlite3.Connection):
        if not db.in_transaction:
            raise ChangeError("CAPTURE_REQUIRES_TRANSACTION")
        if not db.execute("PRAGMA recursive_triggers").fetchone()[0]:
            raise ChangeError("CAPTURE_REQUIRES_RECURSIVE_TRIGGERS")
        self.db = db
        self.layout = table_layout(db, sequence=True)
        self.initial_schema = schema_hash(db)
        self.initial_sequence = self._sequence()
        db.create_function("v5_pack", -1, lambda *row: canonical(encode(row)).decode("ascii"))
        db.execute(f"CREATE TEMP TABLE {quote(DELTA_TABLE)} "
                   "(seq INTEGER PRIMARY KEY, table_name TEXT, before_value TEXT, after_value TEXT)")
        for ordinal, layout in enumerate(self.layout.values()):
            if layout.name == "sqlite_sequence":
                continue
            for operation in ("INSERT", "UPDATE", "DELETE"):
                previous = "NULL" if operation == "INSERT" else sql_image("OLD", layout.observed)
                current = "NULL" if operation == "DELETE" else sql_image("NEW", layout.observed)
                literal = "'" + layout.name.replace("'", "''") + "'"
                name = quote(f"_v5_capture_{ordinal}_{operation}")
                db.execute(
                    f"CREATE TEMP TRIGGER {name} AFTER {operation} ON main.{quote(layout.name)} "
                    f"BEGIN INSERT INTO {quote(DELTA_TABLE)}(table_name,before_value,after_value) "
                    f"VALUES ({literal},{previous},{current}); END"
                )

    def _sequence(self) -> dict[int, Row]:
        if "sqlite_sequence" not in self.layout:
            return {}
        rows = self.db.execute("SELECT rowid,name,seq FROM main.sqlite_sequence ORDER BY rowid")
        return {row[0]: tuple(row) for row in rows}

    def finish(self) -> list[dict]:
        if not self.db.in_transaction or schema_hash(self.db) != self.initial_schema:
            raise ChangeError("SCHEMA_CHANGE_REQUIRES_NEW_EPOCH")
        changes = []
        for name, old, new in self.db.execute(
            f"SELECT table_name,before_value,after_value FROM temp.{quote(DELTA_TABLE)} ORDER BY seq"
        ):
            delta = Delta(name, parse_image(old), parse_image(new))
            record = delta.to_record(self.layout[name])
            if record["before"] != record["after"]:
                changes.append(record)
        final_sequence = self._sequence()
        for key in sorted(self.initial_sequence.keys() | final_sequence.keys()):
            previous = self.initial_sequence.get(key)
            current = final_sequence.get(key)
            if (encode(previous) if previous is not None else None) != (
                encode(current) if current is not None else None
            ):
                delta = Delta("sqlite_sequence", previous, current)
                changes.append(delta.to_record(self.layout[delta.table]))
        return changes


def stored_row(db: sqlite3.Connection, layout: Table, key: Row) -> list[list] | None:
    columns = ",".join(map(quote, layout.observed))
    predicate = " AND ".join(f"{quote(column)} IS ?" for column in layout.key)
    row = db.execute(f"SELECT {columns} FROM main.{quote(layout.name)} WHERE {predicate}", key).fetchone()
    if row is not None and encode(layout.identity(tuple(row))) != encode(key):
        return None
    return encode(tuple(row)) if row is not None else None


def verify_boundary(db: sqlite3.Connection, records: Iterable[dict], *, after: bool) -> None:
    """Check every first/last key observation without modifying business rows."""
    layouts = table_layout(db, sequence=True)
    boundary = {}
    ordered = list(records)
    if after:
        ordered.reverse()
    for item in ordered:
        layout = layouts.get(item.get("table"))
        if layout is None:
            raise ChangeError("UNKNOWN_DELTA_TABLE")
        delta = Delta.from_record(item, layout)
        expected, opposite = (delta.after, delta.before) if after else (delta.before, delta.after)
        key = layout.identity(expected) if expected is not None else None
        other_key = layout.identity(opposite) if opposite is not None else None
        if key is not None:
            boundary.setdefault((layout.name, canonical(encode(key))), (key, encode(expected)))
        if other_key is not None and canonical(encode(other_key)) != canonical(encode(key or ())):
            boundary.setdefault((layout.name, canonical(encode(other_key))), (other_key, None))
    for (name, _), (key, expected) in boundary.items():
        if stored_row(db, layouts[name], key) != expected:
            raise ChangeError(f"TRANSACTION_BOUNDARY_MISMATCH:{name}")


def replay_deltas(db: sqlite3.Connection, records: Iterable[dict], *, reverse: bool = False) -> None:
    """Apply records in caller's transaction with SQLite triggers and FK actions disabled.

    Cascade actions and changes made by business triggers are already present
    in the captured stream. The caller must run foreign_key_check before commit.
    """
    if (not db.in_transaction or db.execute("PRAGMA foreign_keys").fetchone()[0]
            or db.getconfig(sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER)):
        raise ChangeError("REPLAY_CONNECTION_NOT_ISOLATED")
    layouts = table_layout(db, sequence=True)
    ordered = list(records)
    if reverse:
        ordered.reverse()
    sequences = [item for item in ordered if item.get("table") == "sqlite_sequence"]
    sequence_before = None
    if "sqlite_sequence" in layouts:
        sequence_before = list(db.execute("SELECT rowid,name,seq FROM main.sqlite_sequence ORDER BY rowid"))
    for item in (record for record in ordered if record.get("table") != "sqlite_sequence"):
        apply_delta(db, layouts, item, reverse=reverse)
    if sequence_before is not None:
        sequence_after = list(db.execute("SELECT rowid,name,seq FROM main.sqlite_sequence ORDER BY rowid"))
        if sequence_after != sequence_before:
            # The replay inserts cause their own AUTOINCREMENT side effects.
            # Restore the original allocator state and then apply the recorded changes.
            db.execute("DELETE FROM main.sqlite_sequence")
            db.executemany("INSERT INTO main.sqlite_sequence(rowid,name,seq) VALUES(?,?,?)",
                           sequence_before)
    for item in sequences:
        apply_delta(db, layouts, item, reverse=reverse)


def apply_delta(db: sqlite3.Connection, layouts: dict[str, Table], item: dict, *, reverse: bool) -> None:
    layout = layouts.get(item.get("table"))
    if layout is None:
        raise ChangeError("UNKNOWN_DELTA_TABLE")
    delta = Delta.from_record(item, layout)
    old, new = (delta.after, delta.before) if reverse else (delta.before, delta.after)
    old_key = layout.identity(old) if old is not None else None
    new_key = layout.identity(new) if new is not None else None
    lookup = old_key if old_key is not None else new_key
    if stored_row(db, layout, lookup) != (encode(old) if old is not None else None):
        raise ChangeError(f"BEFORE_IMAGE_MISMATCH:{layout.name}")
    if old_key is not None and new_key is not None and old_key != new_key:
        if stored_row(db, layout, new_key) is not None:
            raise ChangeError(f"NEW_KEY_OCCUPIED:{layout.name}")
    predicate = " AND ".join(f"{quote(column)} IS ?" for column in layout.key)
    destination = f"main.{quote(layout.name)}"
    if new is None:
        db.execute(f"DELETE FROM {destination} WHERE {predicate}", old_key)
    else:
        values = tuple(new[layout.observed.index(column)] for column in layout.writable)
        if old is None:
            columns = ",".join(map(quote, layout.writable))
            parameters = ",".join("?" for _ in values)
            db.execute(f"INSERT INTO {destination} ({columns}) VALUES ({parameters})", values)
        else:
            assignments = ",".join(f"{quote(column)}=?" for column in layout.writable)
            db.execute(f"UPDATE {destination} SET {assignments} WHERE {predicate}", values + old_key)
    if stored_row(db, layout, new_key if new_key is not None else old_key) != (
        encode(new) if new is not None else None
    ):
        raise ChangeError(f"AFTER_IMAGE_MISMATCH:{layout.name}")
