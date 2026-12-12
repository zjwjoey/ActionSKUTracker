"""Bounded, streaming registry row deltas for isolated recovery experiments."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from pathlib import Path

from .registry_state_fingerprint import registry_state_fingerprint
from .storage_foundation import StorageError


def _q(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _tables(db: sqlite3.Connection) -> dict[str, list[str]]:
    names = [r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table' AND "
                                      "(name LIKE 'translation_%' OR name LIKE 'terminology_%') ORDER BY name")]
    types = {r[1]: r[4] for r in db.execute('PRAGMA main.table_list')}
    result = {}
    for name in names:
        if types.get(name):
            raise StorageError('REGISTRY_DELTA_WITHOUT_ROWID_UNSUPPORTED')
        cols = [r[1] for r in db.execute(f'PRAGMA table_xinfo({_q(name)})') if r[6] == 0]
        if any(str(c).casefold() in {'rowid', '_rowid_', 'oid'} for c in cols):
            raise StorageError('REGISTRY_DELTA_ROWID_SHADOWED')
        result[name] = cols
    if not result:
        raise StorageError('REGISTRY_DELTA_TABLES_MISSING')
    return result


def _encode(values):
    return [{'bytes_hex': v.hex()} if isinstance(v, bytes) else v for v in values]


def _decode(values):
    if not isinstance(values, list):
        raise StorageError('REGISTRY_DELTA_ROW_INVALID')
    try:
        return [bytes.fromhex(v['bytes_hex']) if isinstance(v, dict) and set(v) == {'bytes_hex'} else v
                for v in values]
    except (TypeError, ValueError) as exc:
        raise StorageError('REGISTRY_DELTA_ROW_INVALID') from exc


def write_registry_delta(base: sqlite3.Connection, current: sqlite3.Connection, output: Path,
                         *, max_bytes: int) -> dict:
    """Write changed rows only; both callers must hold consistent read snapshots."""
    if type(max_bytes) is not int or max_bytes < 1 or not base.in_transaction or not current.in_transaction:
        raise StorageError('REGISTRY_DELTA_SNAPSHOT_REQUIRED')
    tables = _tables(base)
    if tables != _tables(current):
        raise StorageError('REGISTRY_DELTA_SCHEMA_MISMATCH')
    base_fingerprint = registry_state_fingerprint(base)
    target_fingerprint = registry_state_fingerprint(current)
    output = Path(output)
    digest = hashlib.sha256()
    written = changed = 0
    created = False
    try:
        stream = output.open('xb')
        created = True
        with stream:
            def write(row):
                nonlocal written
                data = (json.dumps(row, ensure_ascii=False, separators=(',', ':'), allow_nan=False) + '\n').encode('utf8')
                written += len(data)
                if written > max_bytes:
                    raise StorageError('REGISTRY_DELTA_SIZE_LIMIT')
                digest.update(data)
                stream.write(data)
            write({'format': 'ACTION_REGISTRY_DELTA_V1', 'tables': tables,
                   'base': base_fingerprint, 'target': target_fingerprint})
            for table, cols in tables.items():
                sql = f'SELECT rowid,{",".join(map(_q, cols))} FROM {_q(table)} ORDER BY rowid'
                a, b = iter(base.execute(sql)), iter(current.execute(sql))
                left, right = next(a, None), next(b, None)
                while left is not None or right is not None:
                    if right is None or (left is not None and left[0] < right[0]):
                        rowid, before, after = left[0], list(left[1:]), None
                        left = next(a, None)
                    elif left is None or right[0] < left[0]:
                        rowid, before, after = right[0], None, list(right[1:])
                        right = next(b, None)
                    else:
                        rowid, before, after = left[0], list(left[1:]), list(right[1:])
                        left, right = next(a, None), next(b, None)
                    if before != after:
                        write({'table': table, 'rowid': rowid,
                               'before': None if before is None else _encode(before),
                               'after': None if after is None else _encode(after)})
                        changed += 1
            stream.flush()
            os.fsync(stream.fileno())
    except Exception:
        if created:
            output.unlink(missing_ok=True)
        raise
    return {'sha256': digest.hexdigest(), 'size_bytes': written, 'changed_rows': changed,
            'base': base_fingerprint, 'target': target_fingerprint}


def apply_registry_delta(db: sqlite3.Connection, path: Path, *, expected_sha256: str,
                         intermediate_fingerprint: dict | None = None) -> dict:
    """Apply only exact baseline-or-target rows inside the caller's transaction."""
    if not db.in_transaction:
        raise StorageError('REGISTRY_DELTA_TRANSACTION_REQUIRED')
    db.execute('SAVEPOINT action_registry_delta')
    try:
        result = _apply_registry_delta(db, path, expected_sha256=expected_sha256,
                                       intermediate_fingerprint=intermediate_fingerprint)
    except BaseException:
        db.execute('ROLLBACK TO action_registry_delta')
        db.execute('RELEASE action_registry_delta')
        raise
    db.execute('RELEASE action_registry_delta')
    return result


def _apply_registry_delta(db: sqlite3.Connection, path: Path, *, expected_sha256: str,
                          intermediate_fingerprint: dict | None = None) -> dict:
    path = Path(path)
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    if digest.hexdigest() != expected_sha256:
        raise StorageError('REGISTRY_DELTA_HASH_MISMATCH')
    with path.open('r', encoding='utf8') as stream:
        header = json.loads(next(stream))
    tables = _tables(db)
    if header.get('format') != 'ACTION_REGISTRY_DELTA_V1' or header.get('tables') != tables:
        raise StorageError('REGISTRY_DELTA_SCHEMA_MISMATCH')
    trusted_intermediate = False
    if intermediate_fingerprint is not None:
        if registry_state_fingerprint(db) != intermediate_fingerprint:
            raise StorageError('REGISTRY_DELTA_INTERMEDIATE_MISMATCH')
        trusted_intermediate = True
    db.execute('PRAGMA defer_foreign_keys=ON')
    counts = {'applied': 0, 'already_present': 0}
    for deletions in (False, True):
        with path.open('r', encoding='utf8') as stream:
            next(stream)
            for line in stream:
                item = json.loads(line)
                if (item.get('after') is None) != deletions:
                    continue
                table, rowid = item.get('table'), item.get('rowid')
                if table not in tables or type(rowid) is not int:
                    raise StorageError('REGISTRY_DELTA_ROW_INVALID')
                cols = tables[table]
                row = db.execute(f'SELECT {",".join(map(_q, cols))} FROM {_q(table)} WHERE rowid=?', (rowid,)).fetchone()
                actual = list(row) if row is not None else None
                before = None if item.get('before') is None else _decode(item['before'])
                after = None if item.get('after') is None else _decode(item['after'])
                if any(v is not None and len(v) != len(cols) for v in (before, after)):
                    raise StorageError('REGISTRY_DELTA_ROW_INVALID')
                if actual == after:
                    counts['already_present'] += 1
                    continue
                if actual != before and not trusted_intermediate:
                    raise StorageError(f'REGISTRY_DELTA_ROW_CONFLICT:{table}:{rowid}')
                if after is None:
                    db.execute(f'DELETE FROM {_q(table)} WHERE rowid=?', (rowid,))
                elif actual is None:
                    names = ','.join(map(_q, cols))
                    db.execute(f'INSERT INTO {_q(table)}(rowid,{names}) VALUES({",".join("?" for _ in range(len(cols)+1))})',
                               (rowid, *after))
                else:
                    db.execute(f'UPDATE {_q(table)} SET {",".join(_q(c)+"=?" for c in cols)} WHERE rowid=?',
                               (*after, rowid))
                counts['applied'] += 1
    if db.execute('PRAGMA foreign_key_check').fetchone() is not None:
        raise StorageError('REGISTRY_DELTA_FOREIGN_KEY_FAILURE')
    if registry_state_fingerprint(db) != header.get('target'):
        raise StorageError('REGISTRY_DELTA_TARGET_MISMATCH')
    final_digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            final_digest.update(block)
    if final_digest.hexdigest() != expected_sha256:
        raise StorageError('REGISTRY_DELTA_HASH_CHANGED')
    return counts
