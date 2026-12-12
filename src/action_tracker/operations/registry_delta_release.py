"""Experimental covered leaf-delta release; not connected to production."""
from __future__ import annotations

import json
import re

from .backup_manager import _exclusive_lock, _json, _publish_json, _sync_directory
from .batch_staging import BatchStagingManager, attachment_filename
from .registry_approval_batch import _marker_key, plan_approval_tasks
from .registry_covered_task import _count_digest, read_covered_registry_task
from .storage_foundation import StorageError, read_database, sha256_file


def release_covered_leaf_delta(backups, task_id: str) -> dict:
    """Release one proven leaf delta with a durable, resumable receipt.

    Every retained backup must cover every staged task. Only terminal
    candidate/outcome tasks qualify; claim and ingest evidence is preserved.
    No business or F-drive history files are touched by this function.
    """
    staging = BatchStagingManager(backups.root / 'registry_tasks')
    with (_exclusive_lock(backups.root / 'locks' / 'backup.lock'),
          _exclusive_lock(staging.root / 'staging.lock')):
        if backups.pending_path.exists():
            raise StorageError('REGISTRY_RELEASE_BACKUP_PENDING')
        ids = backups._current()
        if not ids:
            raise StorageError('REGISTRY_RELEASE_BACKUP_MISSING')
        for path in staging.root.iterdir():
            if path.name != 'staging.lock' and not re.fullmatch(r'[a-f0-9]{64}', path.name):
                raise StorageError('REGISTRY_RELEASE_STAGE_INCOMPLETE')
        with read_database(backups.source) as primary:
            primary.execute('BEGIN')
            identity = backups.verifier.identity(primary)
            primary_plan = plan_approval_tasks(primary, staging)
            if primary_plan['unconfirmed'] or primary_plan['confirmed']:
                raise StorageError('REGISTRY_RELEASE_TASK_UNCONFIRMED')
            if primary.execute("SELECT 1 FROM translation_queue WHERE status='CLAIMED' LIMIT 1").fetchone():
                raise StorageError('REGISTRY_RELEASE_ACTIVE_CLAIM')
            marker_row = primary.execute('SELECT value FROM schema_metadata WHERE key=?', (_marker_key(task_id),)).fetchone()
            if marker_row is None:
                raise StorageError('REGISTRY_RELEASE_MARKER_MISSING')
            marker = json.loads(marker_row[0])
            primary_sequence = primary_plan['covered_sequence']
        coverage = []
        for backup_id in ids:
            verified = backups.verify(backup_id)
            if (verified['database_id'], verified['schema_hash']) != (identity['database_id'], identity['schema_hash']):
                raise StorageError('REGISTRY_RELEASE_BACKUP_IDENTITY_MISMATCH')
            with read_database(backups._paths(backup_id)[1], immutable=True) as snapshot:
                plan = plan_approval_tasks(snapshot, staging)
                if plan['unconfirmed'] or plan['confirmed'] or plan['covered_sequence'] != primary_sequence:
                    raise StorageError('REGISTRY_RELEASE_BACKUP_NOT_CAUGHT_UP')
                batch = read_covered_registry_task(snapshot, staging, task_id)
            coverage.append({'backup_id':backup_id, 'sha256':verified['file_sha256']})
        payload = _json(batch.directory / 'payload.json')
        if payload.get('actor') not in {'service:workflow-v2-candidate', 'service:workflow-v2-candidate-batch',
                                       'service:workflow-v2-outcome'}:
            raise StorageError('REGISTRY_RELEASE_LEAF_REQUIRED')
        delta = (payload.get('delta') or {}).get('sha256')
        name = attachment_filename(delta)
        if _count_digest(payload, delta) != 1:
            raise StorageError('REGISTRY_RELEASE_DELTA_REFERENCED')
        for directory in staging.root.iterdir():
            if re.fullmatch(r'[a-f0-9]{64}', directory.name):
                other = _json(directory / 'payload.json')
                if other.get('task_id') != task_id:
                    from .registry_retention_plan import _references
                    if task_id in _references(other):
                        raise StorageError('REGISTRY_RELEASE_TASK_REFERENCED')
        target = batch.directory / name
        receipt_path = batch.directory / 'registry_delta_release.json'
        receipt = {'format':'ACTION_REGISTRY_DELTA_RELEASE_V1', 'task_id':task_id,
                   'marker':marker, 'delta_sha256':delta, 'delta_name':name}
        if receipt_path.is_symlink() or receipt_path.resolve() != receipt_path:
            raise StorageError('REGISTRY_RELEASE_PATH_UNSAFE')
        if receipt_path.exists():
            if receipt_path.is_symlink() or _json(receipt_path) != receipt:
                raise StorageError('REGISTRY_RELEASE_RECEIPT_INVALID')
        else:
            if not target.is_file() or target.is_symlink() or sha256_file(target) != delta:
                raise StorageError('REGISTRY_RELEASE_DELTA_INVALID')
            _publish_json(receipt_path, receipt)
        if target.exists():
            if target.is_symlink() or not target.is_file() or sha256_file(target) != delta:
                raise StorageError('REGISTRY_RELEASE_DELTA_INVALID')
            target.unlink()
            _sync_directory(batch.directory)
        for backup_id in ids:
            with read_database(backups._paths(backup_id)[1], immutable=True) as snapshot:
                read_covered_registry_task(snapshot, staging, task_id)
        return {'status':'COVERED_LEAF_DELTA_RELEASED', 'task_id':task_id,
                'delta_sha256':delta, 'coverage':coverage}
