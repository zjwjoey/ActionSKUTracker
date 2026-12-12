"""Read a covered registry task after its recovery delta was released.

The supplied database must be an already verified selected backup.  This
function never treats a release record alone as proof of backup coverage.
"""
import json

from .backup_manager import _exclusive_lock, _json
from .batch_staging import PreparedBatch, attachment_filename
from .storage_foundation import StorageError, database_identity, read_database


def _count_digest(value, digest: str) -> int:
    if isinstance(value, dict):
        return sum(_count_digest(child, digest) for child in value.values())
    if isinstance(value, list):
        return sum(_count_digest(child, digest) for child in value)
    return int(value == digest)


def read_covered_registry_task(snapshot_db, staging, task_id: str) -> PreparedBatch:
    from .registry_approval_batch import _marker_key
    row = snapshot_db.execute('SELECT value FROM schema_metadata WHERE key=?', (_marker_key(task_id),)).fetchone()
    if row is None:
        raise StorageError('REGISTRY_RELEASE_NOT_COVERED')
    try:
        marker = json.loads(row[0])
    except (ValueError, TypeError) as exc:
        raise StorageError('REGISTRY_RELEASE_MARKER_INVALID') from exc
    identity = database_identity(snapshot_db)
    directory = staging._directory(task_id)
    manifest_path, payload_path = directory / 'batch_manifest.json', directory / 'payload.json'
    if any(path.is_symlink() or path.resolve() != path for path in (directory, manifest_path, payload_path)):
        raise StorageError('REGISTRY_RELEASE_PATH_UNSAFE')
    manifest = _json(manifest_path)
    payload = _json(payload_path)
    if (directory.resolve() != directory or not directory.is_dir() or
        marker.get('format') != 'ACTION_REGISTRY_APPROVAL_COMMIT_V1' or marker.get('task_id') != task_id or
        type(marker.get('sequence')) is not int or marker['sequence'] < 1 or
        marker.get('database_id') != identity['metadata'].get('database_id') or
        marker.get('base_commit_id') != manifest.get('base_commit_id') or
        marker.get('payload_hash') != (manifest.get('files') or {}).get('payload.json') or
        marker.get('evidence_hash') != staging._evidence(manifest) or
        manifest.get('format') != 'ACTION_APPROVED_BATCH_V1' or manifest.get('batch_id') != task_id or
        manifest.get('source_type') != 'REGISTRY_APPROVAL_TASK'):
        raise StorageError('REGISTRY_RELEASE_MARKER_INVALID')
    delta = (payload.get('delta') or {}).get('sha256')
    name = attachment_filename(delta)
    if (manifest.get('files') or {}).get(name) != delta or _count_digest(payload, delta) != 1:
        raise StorageError('REGISTRY_RELEASE_DELTA_INVALID')
    delta_path = directory / name
    if delta_path.exists() or delta_path.is_symlink():
        return staging.read(task_id)
    release_path = directory / 'registry_delta_release.json'
    if release_path.is_symlink() or release_path.resolve() != release_path:
        raise StorageError('REGISTRY_RELEASE_PATH_UNSAFE')
    release = _json(release_path)
    if (release.get('format') != 'ACTION_REGISTRY_DELTA_RELEASE_V1' or
        release.get('task_id') != task_id or release.get('marker') != marker or
        release.get('delta_sha256') != delta or release.get('delta_name') != name):
        raise StorageError('REGISTRY_RELEASE_RECEIPT_INVALID')
    files = staging._files(directory)
    files[name] = delta
    if files != manifest.get('files'):
        raise StorageError('REGISTRY_RELEASE_OTHER_EVIDENCE_CHANGED')
    return PreparedBatch(task_id, marker['payload_hash'], manifest['source_type'], marker['base_commit_id'],
                         marker['evidence_hash'], manifest['created_at_utc'], directory)


def read_existing_registry_task(backups, staging, task_id: str) -> PreparedBatch:
    """Read a released task only after verifying all retained backup copies."""
    release = staging._directory(task_id) / 'registry_delta_release.json'
    if not release.exists() and not release.is_symlink():
        return staging.read(task_id)
    with _exclusive_lock(backups.root / 'locks' / 'backup.lock'):
        if backups.pending_path.exists():
            raise StorageError('REGISTRY_RELEASE_BACKUP_PENDING')
        ids = backups._current()
        if not ids:
            raise StorageError('REGISTRY_RELEASE_BACKUP_MISSING')
        results = []
        for backup_id in ids:
            backups.verify(backup_id)
            with read_database(backups._paths(backup_id)[1], immutable=True) as snapshot:
                results.append(read_covered_registry_task(snapshot, staging, task_id))
        if any(item != results[0] for item in results[1:]):
            raise StorageError('REGISTRY_RELEASE_COVERAGE_MISMATCH')
        return results[0]
