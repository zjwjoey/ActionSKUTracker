"""Conservative, streaming fingerprint of pre-batch translation evidence."""
from __future__ import annotations

import hashlib
import json
import sqlite3

from .storage_foundation import StorageError


def registry_state_fingerprint(db: sqlite3.Connection) -> dict:
    """Include all translation/terminology tables, in stable physical row order.

    Physical order may conservatively flag equivalent databases as different;
    it must never equate changed approvals or source records. Rows are streamed
    so the size of the database does not determine memory consumption.
    """
    names = [str(row[0]) for row in db.execute(
        "SELECT name FROM sqlite_schema WHERE type='table' AND "
        "(name LIKE 'translation_%' OR name LIKE 'terminology_%') ORDER BY name")]
    if not names:
        raise StorageError('REGISTRY_FINGERPRINT_TABLES_MISSING')
    types = {str(row[1]): bool(row[4]) for row in db.execute('PRAGMA main.table_list')}
    result = {}
    for name in names:
        quoted = '"' + name.replace('"', '""') + '"'
        columns = list(db.execute(f'PRAGMA table_info({quoted})'))
        if types.get(name):
            keys = [r[1] for r in sorted((r for r in columns if r[5]), key=lambda x: x[5])]
            if not keys:
                raise StorageError('REGISTRY_FINGERPRINT_PRIMARY_KEY_MISSING')
            order = ','.join('"' + key.replace('"', '""') + '"' for key in keys)
        else:
            if any(str(row[1]).casefold() in {'rowid', '_rowid_', 'oid'} for row in columns):
                raise StorageError('REGISTRY_FINGERPRINT_ROWID_SHADOWED')
            order = 'rowid'
        digest = hashlib.sha256()
        count = 0
        for row in db.execute(f'SELECT * FROM {quoted} ORDER BY {order}'):
            values = [{'bytes_hex': value.hex()} if isinstance(value, bytes) else value for value in row]
            digest.update(json.dumps(values, ensure_ascii=False, separators=(',', ':'),
                                     allow_nan=False).encode('utf8') + b'\n')
            count += 1
        result[name] = {'rows': count, 'sha256': digest.hexdigest()}
    return {'format': 'ACTION_REGISTRY_PRESTATE_V1', 'tables': result}
