"""Witnesses and safe release for closed isolated recovery cycles."""
import hashlib

from .backup_sets import read_json, safe_path, seal, validate_seal, write_immutable
from .storage_foundation import read_database, sha256_file
from .storage_v5_archive import ARCHIVED, RESTORED, repository_id, require_file
from .storage_v5_changes import canonical, encode, quote, table_layout
from .storage_v5_epoch import RecoveryError, epoch_lock


CLOSED = "STORAGE_V51_CLOSED_CYCLE_V1"
PREVIEW = "STORAGE_V51_JOURNAL_RELEASE_PREVIEW_V1"
RELEASED = "STORAGE_V51_JOURNAL_RELEASED_V1"
_BUSINESS_TABLES = {"products", "localization_fields", "product_fact_versions",
                    "price_history", "observations", "commit_batches", "items"}


def fingerprints(db):
    result = {}
    for name, layout in sorted(table_layout(db).items()):
        if name not in _BUSINESS_TABLES:
            continue
        fields = ", ".join(map(quote, layout.observed))
        order = ", ".join(map(quote, layout.key))
        digest = hashlib.sha256()
        count = 0
        for row in db.execute(f"SELECT {fields} FROM main.{quote(name)} ORDER BY {order}"):
            digest.update(canonical(encode(row)) + b"\n")
            count += 1
        result[name] = {"rows": count, "sha256": digest.hexdigest()}
    if not result:
        raise RecoveryError("V51_BUSINESS_FINGERPRINT_TABLES_MISSING")
    return result


def close_cycle(epoch, prior, baseline, entries, live, archived, *, fingerprint_v2=False):
    file = epoch.archive / f"closed-cycle-{prior['sequence']}.json"
    expected = {"contract": CLOSED, "tip": prior, "baseline": baseline,
                "checkpoints": [baseline["head"], *(state for _, state in entries)],
                "archive_hash": archived["document_sha256"]}
    if fingerprint_v2:
        from .storage_v52_fingerprint import CONTRACT, fingerprints_v2

        expected["fingerprint_contract"] = CONTRACT
    if file.exists():
        witness = validate_seal(read_json(safe_path(file)), CLOSED)
        if any(witness[key] != value for key, value in expected.items()):
            raise RecoveryError("V51_CLOSED_WITNESS_MISMATCH")
        if witness.get("fingerprint_contract") != expected.get("fingerprint_contract"):
            raise RecoveryError("V52_CLOSED_FINGERPRINT_CONTRACT_CHANGED")
        require_file(epoch.log, witness["local_journal_sha256"])
        return witness
    computed = fingerprints_v2(live) if fingerprint_v2 else fingerprints(live)
    witness = seal({**expected, "fingerprints": computed,
                    "local_journal_sha256": sha256_file(epoch.log),
                    "local_journal_bytes": epoch.log.stat().st_size})
    write_immutable(file, witness)
    return witness


def _release_preview(epoch, backend, epoch_id, proof_file):
    from .storage_v5_retention import _verified_cycle

    archive, baseline, checkpoints = _verified_cycle(epoch, epoch_id)
    if archive == epoch.archive:
        raise RecoveryError("V51_RELEASE_ACTIVE_CYCLE")
    prior = checkpoints[-1]
    closed = validate_seal(read_json(safe_path(archive / f"closed-cycle-{prior['sequence']}.json")), CLOSED)
    receipt = validate_seal(read_json(safe_path(archive / f"receipt-{prior['sequence']}.json")), ARCHIVED)
    proof_path = safe_path(proof_file)
    if not proof_path.is_relative_to(epoch.scratch) or proof_path.is_relative_to(epoch.root):
        raise RecoveryError("V51_RELEASE_RESTORE_NOT_INDEPENDENT")
    proof = validate_seal(read_json(proof_path), RESTORED)
    rid = repository_id(backend)
    recovered = proof["restored"]
    if (closed["baseline"] != baseline or closed["tip"] != prior
            or closed["archive_hash"] != receipt["document_sha256"]
            or receipt["repository_id"] != rid or proof["repository_id"] != rid
            or proof["receipt_sha256"] != receipt["document_sha256"]
            or recovered["head"] != prior or recovered.get("fingerprints") != closed["fingerprints"]
            or recovered["status"] != recovered["integrity"] or recovered["status"] != "PASS"
            or recovered["foreign_keys"] != "PASS"):
        raise RecoveryError("V51_OLD_CYCLE_RESTORE_NOT_PROVEN")
    for component in ("baseline", "journal"):
        verified = backend.verify_snapshot(receipt[f"{component}_snapshot_id"])
        if verified["status"] != "SNAPSHOT_VERIFIED" or verified["file_count"] != 1:
            raise RecoveryError("V51_OLD_CYCLE_ARCHIVE_NOT_VERIFIED")
    for control in archive.glob("prefix-intent-*.json"):
        seq = control.stem.removeprefix("prefix-intent-")
        if not (archive / f"receipt-{seq}.json").is_file():
            raise RecoveryError("V51_OLD_CYCLE_ARCHIVE_PENDING")
    journal = safe_path(archive.parent / "journal.sqlite3", file=False)
    if any(journal.with_name(journal.name + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise RecoveryError("V51_OLD_JOURNAL_SIDECAR_PRESENT")
    stages = []
    for record in sorted(archive.glob("receipt-*.json")):
        previous = validate_seal(read_json(safe_path(record)), ARCHIVED)
        sequence = previous["tip"]["sequence"]
        if (sequence not in range(len(checkpoints)) or previous["tip"] != checkpoints[sequence]
                or previous["repository_id"] != rid):
            raise RecoveryError("V51_LOCAL_STAGE_NOT_ON_CLOSED_CHAIN")
        if (archive / f"retired-{sequence}.json").exists():
            continue
        stages.append({"sequence": sequence, "sha256": previous["journal_sha256"], "bytes": previous["journal_bytes"]})
    preview = seal({"contract": PREVIEW, "tip": prior, "repository_id": rid, "prefix_stages": stages,
                    "closed_cycle_hash": closed["document_sha256"], "proof_hash": proof["document_sha256"],
                    "journal_sha256": closed["local_journal_sha256"], "journal_bytes": closed["local_journal_bytes"]})
    return archive, journal, preview


def release_local_journal(epoch, backend, epoch_id, proof_file, *, preview_hash=None, failpoint=lambda _: None):
    """A matching preview is required. A durable intent disambiguates a crash after release."""
    with epoch_lock(epoch.lock):
        archive, journal, preview = _release_preview(epoch, backend, epoch_id, proof_file)
        intent = archive / "local-journal-release-intent.json"
        done = archive / "local-journal-released.json"
        result = seal({"contract": RELEASED, "closed_cycle_hash": preview["closed_cycle_hash"],
                       "preview_hash": preview["document_sha256"], "status": "PASS",
                       "released_bytes": preview["journal_bytes"] + sum(stage["bytes"] for stage in preview["prefix_stages"])})
        if done.exists():
            finished = validate_seal(read_json(safe_path(done)), RELEASED)
            original = validate_seal(read_json(safe_path(intent)), PREVIEW)
            if journal.exists() or finished["preview_hash"] != original["document_sha256"]:
                raise RecoveryError("V51_RELEASED_JOURNAL_REAPPEARED")
            if preview_hash is None:
                return original
            if preview_hash != original["document_sha256"]:
                raise RecoveryError("V51_JOURNAL_RELEASE_PREVIEW_MISMATCH")
            return finished
        if journal.exists():
            require_file(journal, preview["journal_sha256"])
        elif not intent.exists() or read_json(safe_path(intent)) != preview:
            raise RecoveryError("V51_LOCAL_JOURNAL_MISSING_WITHOUT_RELEASE_INTENT")
        if preview_hash is None:
            return preview
        if preview_hash != preview["document_sha256"]:
            raise RecoveryError("V51_JOURNAL_RELEASE_PREVIEW_MISMATCH")
        staged_files = []
        for stage in preview["prefix_stages"]:
            path = safe_path(archive / f"prefix-{stage['sequence']}" / "journal.sqlite3", file=False)
            if any(path.with_name(path.name + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
                raise RecoveryError("V51_ARCHIVE_STAGE_SIDECAR_PRESENT")
            if path.exists():
                require_file(path, stage["sha256"])
                if path.stat().st_size != stage["bytes"]:
                    raise RecoveryError("V51_LOCAL_STAGE_SIZE_MISMATCH")
                staged_files.append(path)
            elif not intent.exists():
                raise RecoveryError("V51_LOCAL_STAGE_MISSING_WITHOUT_RELEASE_INTENT")
        write_immutable(intent, preview)
        failpoint("journal-release-intent")
        journal.unlink(missing_ok=True)
        failpoint("journal-release-unlinked")
        for path in staged_files:
            path.unlink()
        write_immutable(done, result)
        return result


def release_worker_restore(scope, workspace, target, receipt, proof_path):
    """Release just the worker's disposable restored db, after publishing evidence."""
    workspace = safe_path(workspace, file=False)
    target = safe_path(target, file=False)
    if (workspace.parent != scope or not workspace.name.startswith("worker-restore-")
            or target != workspace / "restore-worker.sqlite3" or proof_path.parent != workspace):
        raise RecoveryError("V51_WORKER_RESTORE_BOUNDARY")
    proof = validate_seal(read_json(safe_path(proof_path)), RESTORED)
    recovered = proof["restored"]
    if (proof["receipt_sha256"] != receipt["document_sha256"] or recovered["head"] != receipt["tip"]
            or recovered["status"] != "PASS" or not recovered.get("output_sha256")):
        raise RecoveryError("V51_WORKER_RESTORE_RELEASE_NOT_PROVEN")
    marker = workspace / "restore-release.json"
    value = seal({"contract": "STORAGE_V51_WORKER_RESTORE_RELEASE_V1",
                  "proof_sha256": proof["document_sha256"], "bytes": recovered["output_bytes"],
                  "output_sha256": recovered["output_sha256"]})
    if target.exists():
        require_file(target, recovered["output_sha256"])
        write_immutable(marker, value)
        target.unlink()
    elif not marker.exists() or read_json(safe_path(marker)) != value:
        raise RecoveryError("V51_WORKER_RESTORE_MISSING_WITHOUT_RELEASE")
