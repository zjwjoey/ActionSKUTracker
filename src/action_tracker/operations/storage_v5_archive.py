"""Archive an isolated V5 epoch and restore it without the original work database."""
from pathlib import Path
from uuid import uuid4

from .backup_sets import now, read_json, safe_path, seal, validate_seal, write_immutable
from .kopia_backend import BackupBackend
from .storage_foundation import read_database, sha256_file
from .storage_v5_epoch import Epoch, RecoveryError, connection, epoch_lock, head, healthy, no_failpoint
from .storage_v5_changes import sha


STAGED = "STORAGE_V5_SEGMENT_STAGED_V1"
ARCHIVED = "STORAGE_V5_ARCHIVE_RECEIPT_V1"
RESTORED = "STORAGE_V5_INDEPENDENT_RESTORE_RECEIPT_V1"
ARCHIVE_ATTEMPT = "STORAGE_V5_ARCHIVE_ATTEMPT_V1"
REPOSITORY_BINDING = "STORAGE_V5_DATABASE_REPOSITORY_V1"


def repository_id(backend: BackupBackend) -> str:
    status = backend.repository_status()
    current = status.get("repository_id")
    if not current or current != backend.config.expected_repository_id:
        raise RecoveryError("V5_ARCHIVE_REPOSITORY_NOT_BOUND")
    return current


def bind_repository(epoch: Epoch, database_id: str, repository: str) -> None:
    """Pin the only archive destination for this database across workspaces and cycles."""
    registry = safe_path(epoch.scratch / "v5-repositories", file=False)
    registry.mkdir(exist_ok=True)
    path = registry / f"{sha(database_id)}.json"
    expected = seal({"contract": REPOSITORY_BINDING, "database_id": database_id, "repository_id": repository})
    with epoch_lock(path.with_suffix(".lock")):
        if path.exists():
            if validate_seal(read_json(safe_path(path)), REPOSITORY_BINDING) != expected:
                raise RecoveryError("V5_DATABASE_REPOSITORY_CHANGED")
            return
        # Adopt destinations already recorded before the registry existed.
        for pattern in ("*/archive/*.json", "*/cycles/*/archive/*.json"):
            for record in epoch.scratch.glob(pattern):
                value = read_json(safe_path(record))
                contract = value.get("contract")
                if contract not in {ARCHIVED, STAGED, "STORAGE_V5_SEGMENT_INTENT_V1", ARCHIVE_ATTEMPT}:
                    continue
                value = validate_seal(value, contract)
                if (value["tip"]["database_id"] == database_id
                        and value["repository_id"] != repository):
                    raise RecoveryError("V5_DATABASE_REPOSITORY_CHANGED")
        write_immutable(path, expected)


def require_file(path: Path, expected_hash: str) -> None:
    if sha256_file(safe_path(path)) != expected_hash:
        raise RecoveryError("V5_ARCHIVE_FILE_HASH_MISMATCH")


def snapshot_verified(backend: BackupBackend, directory: Path, backup_set_id: str,
                      upload_limit_bytes: int, *, resume_only: bool) -> str:
    snapshot = backend.create_snapshot(directory, backup_set_id=backup_set_id,
                                       upload_limit_bytes=upload_limit_bytes, resume_only=resume_only)
    snapshot_id = snapshot["snapshot_id"]
    result = backend.verify_snapshot(snapshot_id)
    if result["status"] != "SNAPSHOT_VERIFIED" or result["file_count"] != 1:
        raise RecoveryError("V5_ARCHIVE_CONTENT_NOT_VERIFIED")
    return snapshot_id


def pending_prefix_sequences(epoch: Epoch) -> list[int]:
    pending = []
    for intent in epoch.archive.glob("prefix-intent-*.json"):
        sequence = intent.stem.removeprefix("prefix-intent-")
        if not sequence.isascii() or not sequence.isdecimal() or str(int(sequence)) != sequence:
            raise RecoveryError("V51_ARCHIVE_PREFIX_INTENT_INVALID")
        if not (epoch.archive / f"receipt-{sequence}.json").is_file():
            pending.append(int(sequence))
    return sorted(pending)


def archive_epoch(epoch: Epoch, backend: BackupBackend, *, upload_limit_bytes: int,
                  resume_only: bool = False, finish_pending: bool = False, failpoint=no_failpoint) -> dict:
    """Seal one immutable journal prefix and bind it to the epoch's sole baseline.

    The baseline directory is already a staged artifact. Only the journal
    database is copied, under the same writer lock as formal transactions.
    """
    rid = repository_id(backend)
    with epoch_lock(epoch.lock), read_database(epoch.database) as current, connection(epoch.log) as live_log:
        manifest, entries, pending = epoch.verified_chain(live_log)
        tip = entries[-1][1] if entries else manifest["head"]
        if pending is not None or head(current) != tip:
            raise RecoveryError("V5_ARCHIVE_UNRESOLVED_HEAD")
        bind_repository(epoch, tip["database_id"], rid)
        if epoch.base.parent != epoch.generation / "baseline" or set(epoch.base.parent.iterdir()) != {epoch.base}:
            raise RecoveryError("V5_ARCHIVE_DEDICATED_BASELINE_REQUIRED")
        require_file(epoch.base, manifest["sha256"])

        archive = epoch.archive
        archive.mkdir(exist_ok=True)
        checkpoints = [manifest["head"], *(after for _, after in entries)]
        if finish_pending:
            unfinished = pending_prefix_sequences(epoch)
            if unfinished:
                sequence = unfinished[0]
                if sequence not in range(len(checkpoints)):
                    raise RecoveryError("V51_ARCHIVE_PREFIX_OUTSIDE_CHAIN")
                tip = checkpoints[sequence]
                expected = seal({"contract": "STORAGE_V5_SEGMENT_INTENT_V1", "tip": tip, "repository_id": rid})
                if read_json(safe_path(archive / f"prefix-intent-{sequence}.json")) != expected:
                    raise RecoveryError("V51_ARCHIVE_PREFIX_INTENT_INVALID")
        elif resume_only:
            # A successful writer may move HEAD while an earlier sealed prefix
            # still needs verification. Select it from the verified chain.
            for candidate in reversed(checkpoints):
                sequence = candidate["sequence"]
                if ((archive / f"prefix-{sequence}.json").is_file()
                        and not (archive / f"receipt-{sequence}.json").is_file()):
                    tip = candidate
                    break
        segment_dir = archive / f"prefix-{tip['sequence']}"
        control = archive / f"prefix-{tip['sequence']}.json"
        sealed_log = segment_dir / "journal.sqlite3"
        if control.exists():
            preparation = validate_seal(read_json(control), STAGED)
            if preparation["tip"] != tip or preparation["repository_id"] != rid:
                raise RecoveryError("V5_ARCHIVE_STAGED_TIP_MISMATCH")
            require_file(sealed_log, preparation["journal_sha256"])
        else:
            if resume_only:
                raise RecoveryError("V5_ARCHIVE_RESUME_PREPARATION_MISSING")
            intent_path = archive / f"prefix-intent-{tip['sequence']}.json"
            if segment_dir.exists() and not intent_path.exists():
                raise RecoveryError("V5_ARCHIVE_JOURNAL_STAGING_OWNERSHIP_UNKNOWN")
            intent = seal({"contract": "STORAGE_V5_SEGMENT_INTENT_V1", "tip": tip, "repository_id": rid})
            write_immutable(intent_path, intent)
            segment_dir.mkdir(exist_ok=True)
            with connection(sealed_log, new=not sealed_log.exists()) as destination:
                live_log.backup(destination)
                if tip != checkpoints[-1]:
                    # Rebuild only an owned, unsealed attempt at its original boundary.
                    destination.execute("DELETE FROM transactions WHERE sequence>?", (tip["sequence"],))
                failpoint("archive-journal-copied")
                destination.execute("PRAGMA journal_mode=DELETE")
                healthy(destination, full=True)
                copied_manifest, copied_entries, copied_pending = epoch.verified_chain(destination)
            copied_tip = copied_entries[-1][1] if copied_entries else copied_manifest["head"]
            if copied_manifest != manifest or copied_tip != tip or copied_pending is not None:
                raise RecoveryError("V5_ARCHIVE_STAGED_JOURNAL_PROOF_MISMATCH")
            preparation = seal({"contract": STAGED, "tip": tip, "repository_id": rid,
                                "journal_sha256": sha256_file(sealed_log)})
            write_immutable(control, preparation)

        started_at = now()
        # Keep room for the cycle, archive, and attempt filename on Windows.
        stamp = started_at.split("+", 1)[0].replace("-", "").replace(":", "")
        attempt = f"attempt-{stamp}-{uuid4().hex[:12]}"
        progress = {"contract": ARCHIVE_ATTEMPT, "tip": tip, "repository_id": rid}
        write_immutable(archive / f"{attempt}.started.json", seal(
            {**progress, "state": "STARTED", "time": started_at}))
        try:
            uid = tip["epoch_id"]
            base_id = snapshot_verified(backend, epoch.base.parent, f"v5-base-{uid}", upload_limit_bytes,
                                        resume_only=resume_only)
            failpoint("archive-baseline-snapshot-verified")
            journal_id = snapshot_verified(backend, segment_dir, f"v5-journal-{uid}-{tip['sequence']}",
                                           upload_limit_bytes, resume_only=resume_only)
            failpoint("archive-content-verified")
        except Exception as error:
            write_immutable(archive / f"{attempt}.failed.json", seal(
                {**progress, "state": "FAILED", "time": now(), "error_type": type(error).__name__}))
            raise
        receipt = seal({
            "contract": ARCHIVED, "repository_id": rid, "tip": tip,
            "status": "KOPIA_CONTENT_VERIFIED", "baseline_id": manifest["baseline_id"],
            "baseline_snapshot_id": base_id, "baseline_sha256": manifest["sha256"],
            "baseline_bytes": manifest["bytes"], "journal_bytes": sealed_log.stat().st_size,
            "tip_time": entries[tip["sequence"] - 1][0]["created_at"] if tip["sequence"] else manifest["verified_at"],
            "journal_snapshot_id": journal_id, "journal_sha256": preparation["journal_sha256"],
        })
        receipt_file = archive / f"receipt-{tip['sequence']}.json"
        write_immutable(receipt_file, receipt)
        return receipt


def restore_archived(epoch: Epoch, backend: BackupBackend, receipt: dict, target: Path, *,
                     sequence: int | None = None, commit_id: str | None = None,
                     failpoint=no_failpoint, max_target_bytes: int | None = None,
                     capacity_probe=None, with_fingerprints=False, fingerprint_v2=False) -> dict:
    """Resolve and independently recover archived assets in a new isolated work area.

    The receipt must come from a retained source independent of the live
    database. This routine does not remove any archived or temporary assets.
    """
    receipt = validate_seal(receipt, ARCHIVED)
    if receipt.get("status") != "KOPIA_CONTENT_VERIFIED" or repository_id(backend) != receipt["repository_id"]:
        raise RecoveryError("V5_ARCHIVE_RESTORE_RECEIPT_INVALID")
    target = safe_path(target, file=False)
    if (epoch.database.exists() or target.parent != epoch.root
            or not target.name.startswith("restore-") or target.suffix != ".sqlite3"):
        raise RecoveryError("V5_ARCHIVE_RESTORE_REQUIRES_NEW_WORKSPACE")
    for component in ("baseline", "journal"):
        verified = backend.verify_snapshot(receipt[f"{component}_snapshot_id"])
        if verified["status"] != "SNAPSHOT_VERIFIED" or verified["file_count"] != 1:
            raise RecoveryError("V5_ARCHIVE_RESTORE_CONTENT_NOT_VERIFIED")
    if not epoch.log.exists():
        if not epoch.base.parent.exists():
            backend.restore_snapshot(receipt["baseline_snapshot_id"], epoch.base.parent)
        require_file(epoch.base, receipt["baseline_sha256"])
        failpoint("restore-baseline-verified")
        journal_dir = epoch.root / "journal-payload"
        if not journal_dir.exists():
            backend.restore_snapshot(receipt["journal_snapshot_id"], journal_dir)
        unpacked = journal_dir / epoch.log.name
        require_file(unpacked, receipt["journal_sha256"])
        unpacked.rename(epoch.log)
    require_file(epoch.log, receipt["journal_sha256"])
    with connection(epoch.log) as journal:
        manifest, _, _ = epoch.verified_chain(journal)
        if manifest["baseline_id"] != receipt["baseline_id"] or manifest["sha256"] != receipt["baseline_sha256"]:
            raise RecoveryError("V5_ARCHIVE_RECOVERY_ASSETS_NOT_BOUND")
    result = epoch.restore(target, sequence=sequence, commit_id=commit_id, expected_tip=receipt["tip"],
                           consume_archived_base=True, failpoint=failpoint,
                           max_target_bytes=max_target_bytes, capacity_probe=capacity_probe)
    if with_fingerprints or fingerprint_v2:
        if fingerprint_v2:
            from .storage_v52_fingerprint import fingerprints_v2 as fingerprint
        else:
            from .storage_v51_lifecycle import fingerprints as fingerprint
        with read_database(target) as restored:
            restored.execute("BEGIN")
            result["fingerprints"] = fingerprint(restored)
        result["output_sha256"] = sha256_file(target)
        result["output_bytes"] = target.stat().st_size
    proof = seal({"contract": RESTORED, "receipt_sha256": receipt["document_sha256"],
                  "repository_id": receipt["repository_id"], "restored": result})
    write_immutable(epoch.root / f"restore-proof-{result['sequence']}.json", proof)
    return result
