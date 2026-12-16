"""Preserve original business workbooks with the exact matching SQLite backup."""
from __future__ import annotations

import json
import os
import shutil
import uuid
from pathlib import Path

from .backup_manager import _publish_json, _sync_directory
from .storage_foundation import StorageError, projection_audit, sha256_file


class ProjectionCompanion:
    def __init__(self, database: Path, archive: Path, projections: dict[str, Path]):
        self.database = Path(database).resolve()
        self.root = Path(archive).resolve() / 'projections'
        self.projections = {key: Path(value).resolve() for key, value in projections.items()}

    def __call__(self, backup: dict) -> dict:
        backup_id = backup['backup_id']
        # BackupManager already validates its IDs; validate independently here.
        from .backup_manager import BACKUP_ID
        if not BACKUP_ID.fullmatch(backup_id):
            raise StorageError('PROJECTION_BACKUP_ID_INVALID')
        self.root.mkdir(parents=True, exist_ok=True)
        if self.root.resolve() != self.root:
            raise StorageError('PROJECTION_PATH_INVALID')
        final = self.root / backup_id
        if final.exists():
            return self.verify(backup)
        audit = projection_audit(self.database, self.projections)
        if audit['status'] != 'PASS' or audit['identity']['commit_id'] != backup['latest_commit_id']:
            raise StorageError('PROJECTION_NOT_SYNCED_TO_BACKUP')
        if audit['identity']['metadata'].get('database_id') != backup['database_id']:
            raise StorageError('PROJECTION_DATABASE_MISMATCH')
        temporary = self.root / ('.projection-' + uuid.uuid4().hex)
        temporary.mkdir()
        try:
            files = {}
            for key, source in self.projections.items():
                target = temporary / (key + source.suffix)
                with source.open('rb') as src, target.open('xb') as dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
                    dst.flush()
                    os.fsync(dst.fileno())
                actual = sha256_file(target)
                if actual != audit['projections'][key]['expected']:
                    raise StorageError('PROJECTION_COPY_MISMATCH')
                files[key] = {'name': target.name, 'sha256': actual, 'size': target.stat().st_size}
            final_audit = projection_audit(self.database, self.projections)
            if (final_audit['status'] != 'PASS' or final_audit['identity'] != audit['identity'] or
                final_audit['export_sync'] != audit['export_sync']):
                raise StorageError('PROJECTION_SOURCE_CHANGED')
            manifest = {'format': 'ACTION_PROJECTION_COMPANION_V1', 'backup_id': backup_id,
                        'database_id': backup['database_id'], 'commit_id': backup['latest_commit_id'],
                        'backup_sha256': backup['file_sha256'], 'files': files}
            _publish_json(temporary / 'manifest.json', manifest)
            os.rename(temporary, final)
            _sync_directory(self.root)
        finally:
            if temporary.exists() and temporary.parent == self.root and temporary.name.startswith('.projection-'):
                shutil.rmtree(temporary)
        return self.verify(backup)

    def verify(self, backup: dict) -> dict:
        directory = self.root / backup['backup_id']
        if directory.resolve() != directory or not directory.is_dir():
            raise StorageError('PROJECTION_COMPANION_MISSING')
        try:
            manifest = json.loads((directory / 'manifest.json').read_text(encoding='utf8'))
            if (manifest['format'] != 'ACTION_PROJECTION_COMPANION_V1' or
                manifest['backup_id'] != backup['backup_id'] or
                manifest['database_id'] != backup['database_id'] or
                manifest['commit_id'] != backup['latest_commit_id'] or
                manifest['backup_sha256'] != backup['file_sha256'] or
                set(manifest['files']) != {'master', 'known', 'offline'}):
                raise ValueError('identity')
            for entry in manifest['files'].values():
                name = entry['name']
                if Path(name).name != name:
                    raise ValueError('path')
                path = directory / name
                if (path.resolve() != path or not path.is_file() or
                    path.stat().st_size != entry['size'] or sha256_file(path) != entry['sha256']):
                    raise ValueError('file')
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise StorageError('PROJECTION_COMPANION_INVALID') from exc
        return manifest
