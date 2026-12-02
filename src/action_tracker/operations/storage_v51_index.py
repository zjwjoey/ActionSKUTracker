"""Content-addressed exact identities, one immutable segment per closed cycle."""
from bisect import bisect_left
import re
from uuid import uuid4

from .backup_sets import read_json, safe_path, seal, validate_seal, write_immutable
from .storage_v5_changes import sha


CONTRACT = "STORAGE_V51_OPERATION_SEGMENT_V1"
_SHA = re.compile(r"[0-9a-f]{64}")
_TX = re.compile(r"[0-9a-f]{32}")


def segment_path(root, digest):
    if not isinstance(digest, str) or not _SHA.fullmatch(digest):
        raise ValueError("V51_OPERATION_SEGMENT_ID_INVALID")
    return safe_path(root / "operation-index" / digest / "operations.json", file=False)


def segments(root, digest, database_id):
    visited = set()
    while digest is not None:
        if digest in visited:
            raise ValueError("V51_OPERATION_SEGMENT_LOOP")
        visited.add(digest)
        segment = validate_seal(read_json(safe_path(segment_path(root, digest))), CONTRACT)
        if segment["document_sha256"] != digest or segment["tip"]["database_id"] != database_id:
            raise ValueError("V51_OPERATION_SEGMENT_BINDING_MISMATCH")
        rows = segment["operations"]
        last = ""
        for key, tx_id, sequence in rows:
            if (not _SHA.fullmatch(key) or key <= last or not _TX.fullmatch(tx_id)
                    or type(sequence) is not int or sequence <= 0):
                raise ValueError("V51_OPERATION_SEGMENT_ORDER_INVALID")
            last = key
        yield segment
        digest = segment["previous"]


def find_operation(root, digest, database_id, operation_key):
    match = None
    for segment in segments(root, digest, database_id):
        rows = segment["operations"]
        index = bisect_left(rows, operation_key, key=lambda row: row[0])
        if index < len(rows) and rows[index][0] == operation_key:
            if match is not None:
                raise ValueError("V51_DUPLICATE_OPERATION_SEGMENT_ENTRY")
            match = tuple(rows[index][1:])
    return match


def close_segment(root, manifest, entries, legacy, tip):
    existing = manifest.get("operation_index")
    for _ in segments(root, existing, tip["database_id"]):
        pass
    operations = sorted(legacy + [
        [sha([payload["task_id"], payload["run_id"], payload["batch_id"]]), payload["tx_id"], payload["sequence"]]
        for payload, _ in entries
    ])
    if len({row[0] for row in operations}) != len(operations):
        raise ValueError("V51_DUPLICATE_OPERATION_SEGMENT_ENTRY")
    record = seal({"contract": CONTRACT, "status": "PASS", "tip": tip,
                   "previous": existing, "operations": operations})
    digest = record["document_sha256"]
    write_immutable(segment_path(root, digest), record)
    return digest


def recover_segment(epoch, backend, digest):
    """Recover a missing exact segment from its unique verified Kopia snapshot."""
    from .storage_foundation import read_database
    from .storage_v5_archive import bind_repository, repository_id
    from .storage_v5_epoch import epoch_lock, head

    path = segment_path(epoch.root, digest)
    rid = repository_id(backend)
    with epoch_lock(epoch.lock), read_database(epoch.database) as working, read_database(epoch.log) as journal:
        manifest, entries, pending = epoch.verified_chain(journal)
        actual = head(working)
        if pending or actual != (entries[-1][1] if entries else manifest["head"]):
            raise ValueError("V51_INDEX_RECOVERY_ACTIVE_CHAIN_UNRESOLVED")
        bind_repository(epoch, actual["database_id"], rid)
        requested = manifest.get("operation_index")
        visited = set()
        while requested != digest:
            if requested is None or requested in visited:
                raise ValueError("V51_INDEX_RECOVERY_NOT_ON_ACTIVE_CHAIN")
            visited.add(requested)
            item = validate_seal(read_json(safe_path(segment_path(epoch.root, requested))), CONTRACT)
            if item["document_sha256"] != requested or item["tip"]["database_id"] != actual["database_id"]:
                raise ValueError("V51_OPERATION_SEGMENT_BINDING_MISMATCH")
            requested = item["previous"]
        identity = f"v51-index-{digest}"
        matches = backend.list_snapshots(backup_set_id=identity)
        if len(matches) != 1:
            raise ValueError("V51_INDEX_RECOVERY_SNAPSHOT_NOT_UNIQUE")
        snapshot = matches[0]["snapshot_id"]
        checked = backend.verify_snapshot(snapshot)
        if checked["status"] != "SNAPSHOT_VERIFIED" or checked["file_count"] != 1:
            raise ValueError("V51_INDEX_RECOVERY_CONTENT_NOT_VERIFIED")
        folder = epoch.root / ("index-restore-" + uuid4().hex)
        backend.restore_snapshot(snapshot, folder)
        restored = safe_path(folder / "operations.json")
        item = validate_seal(read_json(restored), CONTRACT)
        if item["document_sha256"] != digest or item["tip"]["database_id"] != actual["database_id"]:
            raise ValueError("V51_OPERATION_SEGMENT_BINDING_MISMATCH")
        write_immutable(path, item)
        restored.unlink()
        folder.rmdir()
        return {"status": "PASS", "operation_index": digest, "snapshot_id": snapshot}
