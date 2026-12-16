"""Read-only dependency and coverage analysis for registry recovery evidence.

This planner does not authorize deletion: the existing staging reader still
requires covered manifests and attachments.  Releasable data needs a separate
crash-safe tombstone protocol and restoration tests before it can be removed.
"""
from __future__ import annotations

import re

from .backup_manager import _exclusive_lock, _json
from .batch_staging import BatchStagingManager
from .registry_approval_batch import plan_approval_tasks
from .storage_foundation import StorageError, read_database


def _references(payload: dict) -> set[str]:
    result = set()
    claim = payload.get('claim_request') or {}
    if claim.get('ingest_task_id'):
        result.add(claim['ingest_task_id'])
    for request in (payload.get('candidate_request'), payload.get('outcome_request')):
        if isinstance(request, dict) and request.get('claim_task_id'):
            result.add(request['claim_task_id'])
    batch = payload.get('candidate_batch_request') or {}
    for item in batch.get('candidates') or []:
        if not isinstance(item, dict) or not item.get('claim_task_id'):
            raise StorageError('REGISTRY_RETENTION_DEPENDENCY_INVALID')
        result.add(item['claim_task_id'])
    if any(not isinstance(item, str) or not item for item in result):
        raise StorageError('REGISTRY_RETENTION_DEPENDENCY_INVALID')
    return result


def inspect_registry_retention(backups) -> dict:
    """Inspect all retained backups and staged references; never remove files."""
    staging = BatchStagingManager(backups.root / 'registry_tasks')
    if not staging.root.is_dir():
        return {'status':'NO_REGISTRY_TASKS', 'tasks':[], 'blockers':[]}
    with (_exclusive_lock(backups.root / 'locks' / 'backup.lock'),
          _exclusive_lock(staging.root / 'staging.lock')):
        if backups.pending_path.exists():
            raise StorageError('REGISTRY_RETENTION_BACKUP_PENDING')
        ids = backups._current()
        if not ids:
            raise StorageError('REGISTRY_RETENTION_BACKUP_MISSING')
        blockers = []
        for item in staging.root.iterdir():
            if item.name.startswith('.stage-'):
                blockers.append('UNPUBLISHED_REGISTRY_STAGE')
            elif item.name != 'staging.lock' and not re.fullmatch(r'[a-f0-9]{64}', item.name):
                blockers.append('UNKNOWN_REGISTRY_STAGE_ENTRY')
        with read_database(backups.source) as primary:
            identity = backups.verifier.identity(primary)
            primary_plan = plan_approval_tasks(primary, staging)
        if primary_plan['confirmed']:
            raise StorageError('REGISTRY_RETENTION_PRIMARY_MARKER_MISSING')
        if primary_plan['unconfirmed']:
            blockers.append('REGISTRY_TASK_UNCONFIRMED')
        backup_plans = []
        for backup_id in ids:
            verified = backups.verify(backup_id)
            if (verified['database_id'], verified['schema_hash']) != (identity['database_id'], identity['schema_hash']):
                raise StorageError('REGISTRY_RETENTION_DATABASE_MISMATCH')
            with read_database(backups._paths(backup_id)[1], immutable=True) as db:
                plan = plan_approval_tasks(db, staging)
            backup_plans.append({'backup_id':backup_id, 'sha256':verified['file_sha256'],
                                 'covered_sequence':plan['covered_sequence']})
        staged = {}
        from .registry_covered_task import read_covered_registry_task
        with read_database(backups._paths(ids[0])[1], immutable=True) as snapshot:
            for directory in sorted(staging.root.iterdir()):
                if not re.fullmatch(r'[a-f0-9]{64}', directory.name):
                    continue
                manifest = _json(directory / 'batch_manifest.json')
                task_id = manifest.get('batch_id')
                if staging._directory(task_id) != directory:
                    raise StorageError('STORAGE_STAGED_BATCH_DIRECTORY_MISMATCH')
                release = directory / 'registry_delta_release.json'
                batch = (read_covered_registry_task(snapshot, staging, task_id)
                         if release.exists() or release.is_symlink() else staging.read(task_id))
                staged[task_id] = batch
        covered_sequence = min(item['covered_sequence'] for item in backup_plans)
        rows, dependencies, roots = {}, {}, set()
        for task_id, batch in staged.items():
            payload = _json(batch.directory / 'payload.json')
            deps = _references(payload)
            if deps - set(staged):
                raise StorageError('REGISTRY_RETENTION_DEPENDENCY_MISSING')
            dependencies[task_id] = deps
            receipt = batch.directory / 'registry_committed.json'
            marker = _json(receipt) if receipt.is_file() and not receipt.is_symlink() else None
            sequence = marker.get('sequence') if isinstance(marker, dict) else None
            covered = type(sequence) is int and sequence <= covered_sequence
            if not covered:
                roots.add(task_id)
            delta = (payload.get('delta') or {}).get('sha256')
            from .batch_staging import attachment_filename
            released = bool(delta and not (batch.directory / attachment_filename(delta)).exists())
            rows[task_id] = {'task_id':task_id, 'sequence':sequence, 'covered_by_all_backups':covered,
                             'dependencies':sorted(deps), 'delta_already_released':released}
        # An uncompleted provider attempt can refer to an earlier claim, even
        # if no candidate task was published. Preserve the entire graph until
        # provider-attempt retention has its own proven protocol.
        attempts = backups.root / 'provider_attempts'
        if attempts.exists():
            if attempts.is_symlink() or not attempts.is_dir():
                raise StorageError('REGISTRY_RETENTION_ATTEMPT_PATH_UNSAFE')
            if any(attempts.iterdir()):
                blockers.append('PROVIDER_ATTEMPTS_REQUIRE_RECONCILIATION')
        protected = set(roots)
        pending = list(roots)
        while pending:
            for dependency in dependencies[pending.pop()]:
                if dependency not in protected:
                    protected.add(dependency)
                    pending.append(dependency)
        for task_id, row in rows.items():
            row['needed_by_uncovered_task'] = task_id in protected
            row['future_review_candidate'] = bool(row['covered_by_all_backups'] and task_id not in protected and
                                                   not blockers and not row['delta_already_released'])
        return {'status':'REVIEW_ONLY', 'backup_coverage':backup_plans,
                'blockers':sorted(set(blockers)), 'tasks':sorted(rows.values(), key=lambda x:x['task_id']),
                'deletion_authorized':False}
