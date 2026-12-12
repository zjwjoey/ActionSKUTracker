"""Coordinate a recoverable claim for the exact-replay Workflow V2 path.

Candidates count as complete after reconciling their shared transaction and receipt.
"""
import json
from dataclasses import replace
from pathlib import Path

from .batch_staging import BatchStagingManager, staging_from_config
from .knowledge_snapshot_evidence import capture_configured_runtime_knowledge
from .provider_attempt_evidence import provider_attempt_for_claim
from .storage_foundation import StorageError, read_database
from . import registry_approval_batch as tasks


def process_claimed_provider_batch(cfg, database: Path, *, claim_task_id: str, claim: dict, worker):
    """Process a saved claim with provider or proven local resolutions and QA."""
    database = Path(database)
    if (Path(worker.registry.path).resolve() != database.resolve() or
        not worker.resolver.db_path or Path(worker.resolver.db_path).resolve() != database.resolve()):
        raise StorageError('CANDIDATE_BATCH_DATABASE_MISMATCH')
    if (cfg.get('sqlite_backup_v1') or {}).get('exact_daily_replay') is not True:
        raise StorageError('CANDIDATE_BATCH_EXACT_POLICY_REQUIRED')
    staging = staging_from_config(cfg, database)
    if staging is None:
        raise StorageError('CANDIDATE_BACKUP_REQUIRED')
    task_store = BatchStagingManager(staging.root.parent / 'registry_tasks')
    saved = task_store.read(claim_task_id)
    payload = tasks._json(saved.directory / 'payload.json')
    receipt_path = saved.directory / 'registry_committed.json'
    if not receipt_path.is_file() or receipt_path.is_symlink():
        raise StorageError('CANDIDATE_BATCH_CLAIM_RECEIPT_MISSING')
    receipt = tasks._json(receipt_path)
    items = payload.get('claimed')
    if (saved.source_type != 'REGISTRY_APPROVAL_TASK' or
        payload.get('actor') != 'service:workflow-v2-queue-claim' or payload.get('claim_request') != claim or
        not isinstance(items, list) or len(items) > claim.get('limit', 0) or
        receipt.get('format') != 'ACTION_REGISTRY_APPROVAL_COMMIT_V1' or
        receipt.get('task_id') != claim_task_id or receipt.get('payload_hash') != saved.payload_hash or
        receipt.get('evidence_hash') != saved.evidence_hash):
        raise StorageError('CANDIDATE_BATCH_CLAIM_SCOPE_INVALID')
    with read_database(database) as db:
        db.execute('BEGIN')
        marker = db.execute('SELECT value FROM schema_metadata WHERE key=?', (tasks._marker_key(claim_task_id),)).fetchone()
        if marker is None or json.loads(marker[0]) != receipt:
            raise StorageError('CANDIDATE_BATCH_CLAIM_MARKER_INVALID')
        tasks._validate_claim_request(db, task_store, claim)
    prior = tasks.reconcile_configured_candidate_batch(cfg, database, claim_task_id=claim_task_id)
    prior_results = {}
    if prior['status'] == 'ALREADY_COMMITTED':
        prior_results = dict(zip(prior['queue_ids'], prior['candidate_batch_results']))
    elif prior['status'] != 'NOT_FOUND':
        raise StorageError('CANDIDATE_BATCH_RECONCILE_INVALID')
    pending = []
    attempts = []
    snapshot = None
    engine = worker.resolver.engine
    provider = worker.resolver.provider

    def factory(item, phase):
        nonlocal snapshot
        if prior_results:
            raise StorageError('CANDIDATE_BATCH_ALREADY_FINALIZED')
        if snapshot is None:
            snapshot = capture_configured_runtime_knowledge(cfg, engine)
        attempt = provider_attempt_for_claim(cfg, database, provider, claim_task_id=claim_task_id,
            queue_id=item['queue_id'], phase=phase, attempt_number=1, knowledge_sha256=snapshot['knowledge_sha256'])
        attempts.append(attempt)
        return attempt

    def candidate_reconcile(item):
        result = prior_results.get(item['queue_id'])
        return {'status':'ALREADY_COMMITTED', 'candidate_result':result} if result is not None else {'status':'NOT_FOUND'}

    def sink(*, item, target, terminology, provider, attempt):
        request = {'item':item, 'claim_task_id':claim_task_id, 'worker_id':claim['worker_id'],
                   'target':target, 'terminology':terminology, 'provider':provider}
        if provider.get('is_external') is False:
            if worker.resolver.manual_locks:
                raise StorageError('CANDIDATE_MANUAL_LOCK_PROOF_REQUIRED')
            request['local_resolution_proof'] = 'SQLITE_SNAPSHOT_RESOLVER_V1'
        elif provider.get('is_external') is not True or attempt is None:
            raise StorageError('CANDIDATE_NON_PROVIDER_PROOF_REQUIRED')
        pending.append({'request':request, 'attempt':attempt})

    def outcome_reconcile(item):
        return tasks.reconcile_configured_outcome(cfg, database, claim_task_id=claim_task_id, item=item)

    def outcome_sink(*, item, attempt, **kwargs):
        base = {'item':item, 'claim_task_id':claim_task_id, 'worker_id':claim['worker_id']}
        if kwargs.get('cause') == 'NO_RESOLUTION':
            if worker.resolver.manual_locks:
                raise StorageError('CANDIDATE_MANUAL_LOCK_PROOF_REQUIRED')
            return tasks.run_configured_no_resolution(cfg, database,
                {**base, 'cause':'NO_RESOLUTION', 'action':'BLOCK', 'retry':False, 'error':'NO_RESOLUTION'},
                engine=engine, attempt=attempt, resolution_source=kwargs.get('resolution_source'))
        if kwargs.get('cause') == 'QA_REJECTION':
            candidate = {**base, 'target':kwargs['target'], 'terminology':kwargs['terminology'], 'provider':kwargs['provider']}
            req = {**base, **{key:kwargs[key] for key in ('cause','action','error','retry')}, 'candidate_request':candidate}
            return tasks.run_configured_qa_outcome(cfg, database, req, engine=engine, attempt=attempt)
        error = kwargs['error']
        evidence = attempt.export_evidence()
        hashes = {path.name:digest for digest, path in evidence['attachments'].items()}
        req = {**base, 'cause':'PROVIDER_TERMINAL', 'action':'BLOCK' if 'PROTECTED_TOKEN' in str(error.code).upper() else 'FAIL',
               'retry':False, 'error':f'{error.code}:{error}'[:1000], 'provider_intent_sha256':hashes.get('intent.json'),
               'provider_result_sha256':hashes.get('result.json')}
        return tasks.run_configured_outcome_task(cfg, database, req, artifacts=evidence['attachments'])

    result = worker.process_once(limit=claim['limit'], worker_id=claim['worker_id'], run_id=claim['source_run_id'],
        preclaimed=items, attempt_factory=factory, candidate_sink=sink, candidate_reconcile=candidate_reconcile,
        outcome_sink=outcome_sink, outcome_reconcile=outcome_reconcile)
    if pending:
        committed = tasks.run_configured_candidate_batch_task(cfg, database, claim_task_id=claim_task_id,
                                                               candidates=pending, engine=engine)
        if committed['status'] not in {'COMMITTED', 'ALREADY_COMMITTED'}:
            raise StorageError('CANDIDATE_BATCH_RECEIPT_PENDING')
    return replace(result, provider_calls=sum(attempt.provider_calls for attempt in attempts))
