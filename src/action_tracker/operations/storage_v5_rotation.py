"""Verified isolated recovery-cycle transitions."""
from datetime import datetime, timezone

from .backup_sets import read_json, safe_path, seal, validate_seal, write_immutable
from .storage_foundation import read_database, sha256_file
from .storage_v5_archive import ARCHIVED, STAGED, bind_repository, repository_id, require_file, snapshot_verified
from .storage_v5_changes import HEAD_TABLE, canonical, sha
from .storage_v5_epoch import (
    JOURNAL_DDL, RecoveryError, connection, epoch_lock, head, healthy,
    inherited_operations, no_failpoint, now,
)
from .storage_v5_schema import SchemaMigration, apply_migration
from .storage_v51_index import close_segment, segment_path
from .storage_v51_lifecycle import close_cycle


READY = "STORAGE_V5_ROTATION_READY_V1"
INTENT = "STORAGE_V5_ROTATION_INTENT_V1"
INDEX_ARCHIVE = "STORAGE_V51_OPERATION_ARCHIVE_V1"


def rotation_due(epoch, *, max_age_hours, max_log_bytes, max_transactions,
                 replay_seconds_per_transaction, max_replay_seconds):
    limits = (max_age_hours, max_log_bytes, max_transactions,
              replay_seconds_per_transaction, max_replay_seconds)
    if any(type(value) is not int or value <= 0 for value in limits):
        raise RecoveryError("ROTATION_THRESHOLDS_INVALID")
    with epoch_lock(epoch.lock), read_database(epoch.log) as journal, read_database(epoch.database) as working:
        manifest, entries, pending = epoch.verified_chain(journal)
        tip = entries[-1][1] if entries else manifest["head"]
        if pending or head(working) != tip:
            raise RecoveryError("ROTATION_ACTIVE_EPOCH_UNRESOLVED")
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(manifest["verified_at"])).total_seconds()
        log_bytes = epoch.log.stat().st_size
        replay = len(entries) * replay_seconds_per_transaction
        facts = (("BASELINE_AGE", age, max_age_hours * 3600), ("JOURNAL_BYTES", log_bytes, max_log_bytes),
                 ("TRANSACTION_COUNT", len(entries), max_transactions), ("ESTIMATED_REPLAY_SECONDS", replay, max_replay_seconds))
        return {"status": "PASS", "epoch_id": tip["epoch_id"], "head": tip,
                "due": [name for name, actual, threshold in facts if actual >= threshold],
                "observed": {name: actual for name, actual, _ in facts}}


def state_at(manifest, entries):
    return entries[-1][1] if entries else manifest["head"]


def migration_identity(migration):
    if migration is None:
        return {}
    return {"schema_migration": {"sha256": migration.digest, "target_schema_hash": migration.target_schema_hash}}


def successor_id(prior, repository, migration):
    return sha([prior, repository, "successor", *migration_identity(migration).values()])[:32]


def switch_head(db, successor):
    db.execute(f"UPDATE main.{HEAD_TABLE} SET epoch_id=:epoch_id,schema_hash=:schema_hash,sequence=:sequence,"
               "tx_id=:tx_id,journal_hash=:journal_hash WHERE singleton=1", successor)


def archive_operation_index(epoch, backend, index, rid, upload_limit):
    receipt_path = epoch.root / "operation-index-receipts" / f"{index}.json"
    source = segment_path(epoch.root, index)
    if receipt_path.exists():
        evidence = validate_seal(read_json(safe_path(receipt_path)), INDEX_ARCHIVE)
        if (evidence["operation_index"] != index or evidence["repository_id"] != rid
                or evidence["file_sha256"] != sha256_file(source)):
            raise RecoveryError("V51_INDEX_ARCHIVE_RECEIPT_MISMATCH")
        snapshot = backend.verify_snapshot(evidence["snapshot_id"])
        if snapshot["status"] != "SNAPSHOT_VERIFIED" or snapshot["file_count"] != 1:
            raise RecoveryError("V51_INDEX_ARCHIVE_NOT_VERIFIED")
    else:
        snapshot = snapshot_verified(backend, source.parent, f"v51-index-{index}", upload_limit,
                                     resume_only=False)
        evidence = seal({"contract": INDEX_ARCHIVE, "operation_index": index,
                         "repository_id": rid, "snapshot_id": snapshot, "file_sha256": sha256_file(source),
                         "bytes": source.stat().st_size})
        write_immutable(receipt_path, evidence)
    return evidence["document_sha256"]


def build_baseline(epoch, baseline, prior, successor, failpoint, migration=None):
    baseline.parent.mkdir(exist_ok=True)
    with read_database(epoch.database) as source, connection(baseline, new=not baseline.exists()) as dest:
        def observe(_status, _remaining, _total):
            failpoint("rotation-copy-progress")
        source.backup(dest, pages=256, progress=observe)
        dest.execute("PRAGMA journal_mode=DELETE")
        if head(dest) != prior:
            raise RecoveryError("ROTATION_SNAPSHOT_HEAD_CHANGED")
        dest.execute("BEGIN IMMEDIATE")
        if migration is not None:
            apply_migration(dest, migration, lambda: failpoint("rotation-schema-stage-capacity"))
        switch_head(dest, successor)
        healthy(dest, full=True)
        if head(dest) != successor:
            raise RecoveryError("ROTATION_BASELINE_HEAD_MISMATCH")
        dest.commit()


def build_journal(epoch, output, manifest, operations):
    with connection(output, new=not output.exists()) as db:
        if not db.execute("SELECT 1 FROM main.sqlite_schema").fetchone():
            db.executescript("BEGIN IMMEDIATE;\n" + JOURNAL_DDL)
            if operations is not None:
                db.execute("CREATE TABLE previous_operations(operation_key TEXT PRIMARY KEY,tx_id TEXT NOT NULL,"
                           "sequence INTEGER NOT NULL) STRICT")
                db.executemany("INSERT INTO previous_operations VALUES(?,?,?)", operations)
            db.execute("INSERT INTO epoch_info VALUES(1,?)", (canonical(manifest).decode("ascii"),))
            db.commit()
        stored, entries, pending = epoch.verified_chain(db)
        if stored != manifest or entries or pending:
            raise RecoveryError("ROTATION_STAGED_JOURNAL_MISMATCH")


def publish(epoch, backend, root, manifest, journal, max_upload_bytes, rid):
    successor = manifest["head"]
    uid = successor["epoch_id"]
    base_snapshot = snapshot_verified(backend, root / "baseline", f"v5-base-{uid}",
                                      max_upload_bytes, resume_only=False)
    archive = root / "archive"
    archive.mkdir(exist_ok=True)
    stage = archive / "prefix-0"
    stage.mkdir(exist_ok=True)
    sealed_log = stage / "journal.sqlite3"
    if not sealed_log.exists():
        with connection(journal) as source, connection(sealed_log, new=True) as dest:
            source.backup(dest)
    with read_database(sealed_log) as db:
        stored, entries, pending = epoch.verified_chain(db)
    if stored != manifest or entries or pending:
        raise RecoveryError("ROTATION_SEALED_JOURNAL_MISMATCH")
    journal_sha256 = sha256_file(sealed_log)
    write_immutable(archive / "prefix-0.json", seal({"contract": STAGED, "tip": successor,
                    "repository_id": rid, "journal_sha256": journal_sha256}))
    journal_snapshot = snapshot_verified(backend, stage, f"v5-journal-{uid}-0", max_upload_bytes,
                                         resume_only=False)
    value = seal({
        "contract": ARCHIVED, "repository_id": rid, "tip": successor,
        "status": "KOPIA_CONTENT_VERIFIED", "baseline_id": manifest["baseline_id"],
        "baseline_snapshot_id": base_snapshot, "baseline_sha256": manifest["sha256"],
        "baseline_bytes": manifest["bytes"], "journal_snapshot_id": journal_snapshot,
        "journal_bytes": sealed_log.stat().st_size, "journal_sha256": journal_sha256,
        "tip_time": manifest["verified_at"],
    })
    write_immutable(archive / "receipt-0.json", value)
    return value


def independently_verify(epoch, backend, root, receipt):
    check = root / "verification"
    check.mkdir(exist_ok=True)
    files = []
    for component, name in (("baseline", "baseline.sqlite3"), ("journal", "journal.sqlite3")):
        folder = check / component
        file = folder / name
        if folder.is_dir() and not any(folder.iterdir()):
            safe_path(folder, file=False).rmdir()
        if not folder.exists():
            backend.restore_snapshot(receipt[f"{component}_snapshot_id"], folder)
        require_file(file, receipt[f"{component}_sha256"])
        files.append(file)
    baseline, journal = files
    with read_database(baseline, immutable=True) as db:
        if head(db) != receipt["tip"]:
            raise RecoveryError("ROTATION_INDEPENDENT_HEAD_MISMATCH")
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchone():
            raise RecoveryError("ROTATION_INDEPENDENT_INTEGRITY_FAILED")
    with read_database(journal, immutable=True) as db:
        manifest, entries, pending = epoch.verified_chain(db)
        if manifest["baseline_id"] != receipt["baseline_id"] or entries or pending:
            raise RecoveryError("ROTATION_INDEPENDENT_JOURNAL_MISMATCH")
    return files


def staged_rotation_head(epoch, *, expected_epoch_id, repository, migration=None):
    """Return the active HEAD only when the successor's full copy is already charged."""
    with read_database(epoch.database) as live:
        prior = head(live)
    if prior["epoch_id"] != expected_epoch_id:
        return None
    uid = successor_id(prior, repository, migration)
    stage = safe_path(epoch.root / "cycles" / uid, file=False)
    baseline = stage / "baseline" / "baseline.sqlite3"
    built = stage / "baseline-proof.json"
    if not (baseline.is_file() and built.is_file()):
        return None
    intent = validate_seal(read_json(safe_path(stage / "intent.json")), INTENT)
    previous = validate_seal(read_json(safe_path(epoch.archive / f"receipt-{prior['sequence']}.json")), ARCHIVED)
    manifest = read_json(safe_path(built))
    if (intent["prior_head"] != prior or intent["next_head"]["epoch_id"] != uid
            or intent["repository_id"] != repository or previous["repository_id"] != repository
            or intent["predecessor_receipt_hash"] != previous["document_sha256"] or previous["tip"] != prior
            or manifest["head"] != intent["next_head"] or manifest["previous"] != prior
            or intent.get("schema_migration") != migration_identity(migration).get("schema_migration")
            or manifest["bytes"] != baseline.stat().st_size):
        raise RecoveryError("ROTATION_STAGED_CAPACITY_PROOF_MISMATCH")
    require_file(baseline, manifest["sha256"])
    return prior


def rotate(epoch, backend, *, expected_epoch_id, max_upload_bytes, failpoint=no_failpoint,
           staged_predecessor=None, migration: SchemaMigration | None = None, fingerprint_v2=False):
    """Switch HEAD to a complete, independently recovered cycle in one SQLite commit.

    Production activation is outside this isolated workspace API. The caller
    holds application capacity admission across the Kopia operations.
    """
    rid = repository_id(backend)
    with epoch_lock(epoch.lock), connection(epoch.database) as live:
        live.execute("BEGIN IMMEDIATE")
        prior = head(live)
        identity = migration_identity(migration)
        bind_repository(epoch, prior["database_id"], rid)
        if staged_predecessor is not None and prior != staged_predecessor:
            raise RecoveryError("ROTATION_STAGED_CAPACITY_HEAD_CHANGED")
        if prior["epoch_id"] != expected_epoch_id:
            current = epoch.root / "cycles" / prior["epoch_id"] / "ready.json"
            if current.is_file():
                ready = validate_seal(read_json(safe_path(current)), READY)
                if (ready["prior_head"]["epoch_id"] == expected_epoch_id and ready["next_head"]["epoch_id"] == prior["epoch_id"]
                        and ready["repository_id"] == rid and ready.get("schema_migration") == identity.get("schema_migration")):
                    return {"status": "PASS", "outcome": "ALREADY_ROTATED", "receipt": ready}
            raise RecoveryError("ROTATION_EXPECTED_EPOCH_MISMATCH")
        with read_database(epoch.log) as log:
            manifest, entries, pending = epoch.verified_chain(log)
            inherited = inherited_operations(log)
        if pending or state_at(manifest, entries) != prior:
            raise RecoveryError("ROTATION_ACTIVE_EPOCH_UNRESOLVED")
        predecessor_path = epoch.archive / f"receipt-{prior['sequence']}.json"
        predecessor = validate_seal(read_json(safe_path(predecessor_path)), ARCHIVED)
        if predecessor["tip"] != prior or predecessor["repository_id"] != rid:
            raise RecoveryError("ROTATION_PREDECESSOR_NOT_ARCHIVED")
        for component in ("baseline", "journal"):
            if backend.verify_snapshot(predecessor[f"{component}_snapshot_id"])["status"] != "SNAPSHOT_VERIFIED":
                raise RecoveryError("ROTATION_PREDECESSOR_NOT_ARCHIVED")

        if migration is not None and migration.target_schema_hash == prior["schema_hash"]:
            raise RecoveryError("V5_SCHEMA_MIGRATION_NO_CHANGE")
        new_id = successor_id(prior, rid, migration)
        root = safe_path(epoch.root / "cycles" / new_id, file=False)
        if staged_predecessor is not None and not (
            (root / "baseline" / "baseline.sqlite3").is_file() and (root / "baseline-proof.json").is_file()
        ):
            raise RecoveryError("ROTATION_STAGED_CAPACITY_FILE_CHANGED")
        root.mkdir(parents=True, exist_ok=True)
        built = root / "baseline-proof.json"
        staged_manifest = read_json(safe_path(built)) if built.exists() else None
        operations = None
        if staged_manifest and "operation_index" not in staged_manifest:
            # Complete a rotation staged by V5 in its original journal format.
            operations = sorted(inherited + [
                [sha([item["task_id"], item["run_id"], item["batch_id"]]), item["tx_id"], item["sequence"]]
                for item, _ in entries
            ])
            index_fields = {"operations_hash": sha(operations)}
            anchor = sha(["STORAGE_V5_ROTATION", prior, new_id])
            closure = {}
        else:
            index = close_segment(epoch.root, manifest, entries, inherited, prior)
            index_fields = {"operation_index": index, "operations_hash": index}
            anchor = sha(["STORAGE_V51_ROTATION", prior, new_id, index])
            closure = {"closed_cycle_hash": close_cycle(
                epoch, prior, manifest, entries, live, predecessor,
                fingerprint_v2=fingerprint_v2)["document_sha256"]}
        successor = {**prior, "epoch_id": new_id, "sequence": 0, "tx_id": "baseline",
                     "journal_hash": anchor}
        if migration is not None:
            successor["schema_hash"] = migration.target_schema_hash
        intent = seal({"contract": INTENT, "prior_head": prior, "next_head": successor,
                       "predecessor_receipt_hash": predecessor["document_sha256"], "repository_id": rid,
                       **identity, **closure})
        ready_path = root / "ready.json"
        write_immutable(root / "intent.json", intent)
        index_evidence = {}
        if "operation_index" in index_fields:
            index_evidence = {"index_archive_hash": archive_operation_index(
                epoch, backend, index_fields["operation_index"], rid, max_upload_bytes)}
        files = []
        if ready_path.exists():
            ready = validate_seal(read_json(safe_path(ready_path)), READY)
            receipt = validate_seal(read_json(safe_path(root / "archive" / "receipt-0.json")), ARCHIVED)
            if (ready["next_head"] != successor or ready["prior_head"] != prior
                    or ready["archive_receipt_hash"] != receipt["document_sha256"]
                    or ready.get("schema_migration") != identity.get("schema_migration")
                    or ready.get("index_archive_hash") != index_evidence.get("index_archive_hash")
                    or ready.get("closed_cycle_hash") != closure.get("closed_cycle_hash")):
                raise RecoveryError("ROTATION_READY_PROOF_MISMATCH")
            require_file(root / "baseline" / "baseline.sqlite3", receipt["baseline_sha256"])
            require_file(root / "journal.sqlite3", ready["active_journal_sha256"])
            for component in ("baseline", "journal"):
                if backend.verify_snapshot(receipt[f"{component}_snapshot_id"])["status"] != "SNAPSHOT_VERIFIED":
                    raise RecoveryError("ROTATION_READY_ARCHIVE_UNVERIFIED")
        else:
            baseline = root / "baseline" / "baseline.sqlite3"
            archived = root / "archive" / "receipt-0.json"
            if not built.exists():
                build_baseline(epoch, baseline, prior, successor, failpoint, migration)
                next_manifest = {"baseline_id": sha([new_id, "baseline"])[:32], "head": successor,
                                 "sha256": sha256_file(baseline), "bytes": baseline.stat().st_size,
                                 "previous": prior, "verified_at": now(), **index_fields}
                write_immutable(built, next_manifest)
            else:
                next_manifest = staged_manifest
                if (next_manifest["head"] != successor or next_manifest["previous"] != prior
                        or any(next_manifest.get(key) != value for key, value in index_fields.items())):
                    raise RecoveryError("ROTATION_STAGED_BASELINE_MISMATCH")
            journal = root / "journal.sqlite3"
            build_journal(epoch, journal, next_manifest, operations)
            if archived.exists():
                receipt = validate_seal(read_json(safe_path(archived)), ARCHIVED)
                if (receipt["tip"] != successor or receipt["baseline_id"] != next_manifest["baseline_id"]
                        or receipt["baseline_sha256"] != next_manifest["sha256"] or receipt["repository_id"] != rid):
                    raise RecoveryError("ROTATION_STAGED_ARCHIVE_MISMATCH")
                for component in ("baseline", "journal"):
                    if backend.verify_snapshot(receipt[f"{component}_snapshot_id"])["status"] != "SNAPSHOT_VERIFIED":
                        raise RecoveryError("ROTATION_STAGED_ARCHIVE_UNVERIFIED")
            else:
                require_file(baseline, next_manifest["sha256"])
                receipt = publish(epoch, backend, root, next_manifest, journal, max_upload_bytes, rid)
            failpoint("rotation-archive-verified")
            # The new candidate's local staged file is replaceable from its
            # bound verified archive. Keep the old epoch and its base intact.
            # Restoring into a separate directory avoids a simultaneous second
            # full file for the new epoch.
            if baseline.exists():
                require_file(baseline, receipt["baseline_sha256"])
                safe_path(baseline).unlink()
            failpoint("rotation-stage-released")
            files = independently_verify(epoch, backend, root, receipt)
            restored_baseline, restored_journal = files
            restored_baseline.rename(baseline)
            files = [restored_journal]
            ready = seal({"contract": READY, "prior_head": prior, "next_head": successor,
                          "archive_receipt_hash": receipt["document_sha256"], "repository_id": rid,
                          "active_journal_sha256": sha256_file(journal), **identity, **index_evidence, **closure})
            write_immutable(ready_path, ready)
        # Once the proof is durable, release only the two independently
        # restored files in this attempt. Its archive and local base remain.
        for file in files:
            safe_path(file).unlink()
        failpoint("rotation-before-switch")
        if migration is not None:
            apply_migration(live, migration, lambda: failpoint("rotation-schema-live-capacity"))
            healthy(live, full=True)
            failpoint("rotation-schema-applied")
        switch_head(live, successor)
        if head(live) != successor:
            raise RecoveryError("ROTATION_SWITCH_HEAD_MISMATCH")
        live.commit()
        failpoint("rotation-after-switch")
        return {"status": "PASS", "outcome": "ROTATED", "receipt": ready}
