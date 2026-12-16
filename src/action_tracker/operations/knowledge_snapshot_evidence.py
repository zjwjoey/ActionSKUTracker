"""Bounded, immutable knowledge inputs for experimental candidate QA replay."""
from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
from pathlib import Path

from ..localization.knowledge import KnowledgeLoader
from .storage_foundation import StorageError, sha256_file


def freeze_knowledge(value):
    if isinstance(value, dict):
        pairs = [[freeze_knowledge(key), freeze_knowledge(item)] for key, item in value.items()]
        pairs.sort(key=lambda pair:json.dumps(pair[0], ensure_ascii=False, sort_keys=True))
        return {'__type__':'dict', 'items':pairs}
    if isinstance(value, (set, frozenset)):
        items = sorted((freeze_knowledge(item) for item in value), key=lambda item:json.dumps(item, ensure_ascii=False, sort_keys=True))
        return {'__type__':'set', 'items':items}
    if isinstance(value, tuple):
        return {'__type__':'tuple', 'items':[freeze_knowledge(item) for item in value]}
    if isinstance(value, list):
        return {'__type__':'list', 'items':[freeze_knowledge(item) for item in value]}
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    raise StorageError('KNOWLEDGE_SNAPSHOT_VALUE_INVALID')


def thaw_knowledge(value):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if not isinstance(value, dict) or set(value) != {'__type__','items'} or not isinstance(value['items'], list):
        raise StorageError('KNOWLEDGE_SNAPSHOT_VALUE_INVALID')
    kind, items = value['__type__'], value['items']
    try:
        if kind == 'dict':
            pairs = [(thaw_knowledge(pair[0]), thaw_knowledge(pair[1])) for pair in items if isinstance(pair, list) and len(pair) == 2]
            result = dict(pairs)
            if len(pairs) != len(items) or len(result) != len(items):
                raise StorageError('KNOWLEDGE_SNAPSHOT_VALUE_INVALID')
            return result
        if kind == 'set':
            result = set(thaw_knowledge(item) for item in items)
            if len(result) != len(items):
                raise StorageError('KNOWLEDGE_SNAPSHOT_VALUE_INVALID')
            return result
        if kind == 'tuple': return tuple(thaw_knowledge(item) for item in items)
        if kind == 'list': return [thaw_knowledge(item) for item in items]
    except (TypeError, ValueError) as exc:
        raise StorageError('KNOWLEDGE_SNAPSHOT_VALUE_INVALID') from exc
    raise StorageError('KNOWLEDGE_SNAPSHOT_VALUE_INVALID')


def _knowledge_hash(knowledge: dict) -> str:
    try:
        raw = json.dumps(knowledge, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf8')
    except (TypeError, ValueError) as exc:
        raise StorageError('KNOWLEDGE_SNAPSHOT_VALUE_INVALID') from exc
    return hashlib.sha256(raw).hexdigest()


def capture_knowledge_snapshot(directory: Path, *, max_bytes: int = 128 * 1024**2) -> dict:
    """Read the complete loader input from one stable directory; do not modify it."""
    directory = Path(directory).resolve()
    if not directory.is_dir() or type(max_bytes) is not int or max_bytes < 1:
        raise StorageError('KNOWLEDGE_SNAPSHOT_DIRECTORY_INVALID')
    paths = sorted(directory.glob('*.csv'), key=lambda item:item.name)
    if any(path.is_symlink() or path.resolve() != path or not path.is_file() for path in paths):
        raise StorageError('KNOWLEDGE_SNAPSHOT_PATH_UNSAFE')
    if sum(path.stat().st_size for path in paths) > max_bytes:
        raise StorageError('KNOWLEDGE_SNAPSHOT_TOO_LARGE')
    files = [{'name':path.name, 'sha256':sha256_file(path), 'size':path.stat().st_size} for path in paths]
    artifacts = {item['sha256']:path for item, path in zip(files, paths)}
    knowledge = load_knowledge_snapshot(files, artifacts, max_bytes=max_bytes)
    after = sorted(directory.glob('*.csv'), key=lambda item:item.name)
    if after != paths or any(path.is_symlink() or path.stat().st_size != item['size'] or
                             sha256_file(path) != item['sha256'] for path, item in zip(paths, files)):
        raise StorageError('KNOWLEDGE_SNAPSHOT_SOURCE_CHANGED')
    return {'format':'ACTION_KNOWLEDGE_SNAPSHOT_V1', 'source_directory':str(directory),
            'files':files, 'knowledge':knowledge, 'knowledge_sha256':_knowledge_hash(knowledge),
            'attachments':artifacts}


def capture_configured_runtime_knowledge(cfg: dict, engine, *, max_bytes: int = 128 * 1024**2) -> dict:
    """Bind the snapshot to the same dictionary path and policy as the runtime."""
    configured = (cfg.get('paths') or {}).get('dictionary')
    if not configured:
        if not cfg.get('project_root'):
            raise StorageError('KNOWLEDGE_CONFIG_PATH_MISSING')
        configured = Path(cfg['project_root']) / 'runtime' / 'dictionary'
    directory = Path(configured)
    if not directory.is_absolute():
        raise StorageError('KNOWLEDGE_CONFIG_PATH_INVALID')
    expected_policy = str((cfg.get('localization') or {}).get('policy_version') or 'CHINESE_LOCALIZATION_STANDARD_V1')
    if (str(getattr(engine, 'policy_version', '') or '') != expected_policy or
        getattr(engine, 'experimental_historical_candidates', None) is not False):
        raise StorageError('KNOWLEDGE_RUNTIME_POLICY_CHANGED')
    snapshot = capture_knowledge_snapshot(directory, max_bytes=max_bytes)
    if freeze_knowledge(getattr(engine, 'knowledge', None)) != snapshot['knowledge']:
        raise StorageError('KNOWLEDGE_RUNTIME_CONTENT_CHANGED')
    snapshot['policy_version'] = expected_policy
    return snapshot


def load_knowledge_snapshot(files: list, artifacts: dict, *, max_bytes: int = 128 * 1024**2) -> dict:
    """Rebuild from verified attachment files in an isolated temporary directory."""
    if not isinstance(files, list) or not isinstance(artifacts, dict) or type(max_bytes) is not int or max_bytes < 1:
        raise StorageError('KNOWLEDGE_SNAPSHOT_INVALID')
    names = set()
    size = 0
    with tempfile.TemporaryDirectory(prefix='action-knowledge-replay-') as scratch:
        root = Path(scratch)
        for item in files:
            if not isinstance(item, dict):
                raise StorageError('KNOWLEDGE_SNAPSHOT_INVALID')
            name, digest, expected = item.get('name'), item.get('sha256'), item.get('size')
            if (not isinstance(name, str) or Path(name).name != name or not name.lower().endswith('.csv') or
                name.casefold() in names or not isinstance(digest, str) or len(digest) != 64 or
                type(expected) is not int or expected < 0 or digest not in artifacts):
                raise StorageError('KNOWLEDGE_SNAPSHOT_INVALID')
            names.add(name.casefold())
            size += expected
            if size > max_bytes:
                raise StorageError('KNOWLEDGE_SNAPSHOT_TOO_LARGE')
            source = Path(artifacts[digest])
            if source.is_symlink() or not source.is_file() or source.stat().st_size != expected or sha256_file(source) != digest:
                raise StorageError('KNOWLEDGE_SNAPSHOT_ATTACHMENT_CHANGED')
            destination = root / name
            with source.open('rb') as src, destination.open('xb') as dst:
                shutil.copyfileobj(src, dst, length=1024 * 1024)
            if sha256_file(destination) != digest:
                raise StorageError('KNOWLEDGE_SNAPSHOT_ATTACHMENT_CHANGED')
        return freeze_knowledge(KnowledgeLoader(root).load())
