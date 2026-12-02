"""Retention Preview over V5 recovery-point receipts in an isolated workspace."""
from datetime import datetime
import re

from .backup_sets import read_json, safe_path, seal, validate_seal, write_immutable
from .storage_v5_archive import ARCHIVED, RESTORED, STAGED, repository_id, require_file
from .storage_foundation import read_database
from .storage_v5_epoch import RecoveryError, epoch_lock, head


def release_local_baseline(epoch, backend, receipt_path, proof_path):
    """Release a rotated isolated baseline after proving independent recovery."""
    from .storage_v5_rotation import INTENT, READY

    receipt_path = safe_path(receipt_path)
    proof_path = safe_path(proof_path)
    if not receipt_path.is_relative_to(epoch.root) or not proof_path.is_relative_to(epoch.scratch):
        raise RecoveryError("V5_BASELINE_RELEASE_PROOF_OUTSIDE_SCOPE")
    receipt = validate_seal(read_json(receipt_path), ARCHIVED)
    prior = receipt["tip"]
    old_root = receipt_path.parent.parent
    expected_dirs = {epoch.root, epoch.root / "cycles" / prior["epoch_id"]}
    if (old_root not in expected_dirs or receipt_path != old_root / "archive" / f"receipt-{prior['sequence']}.json"
            or old_root == epoch.generation):
        raise RecoveryError("V5_BASELINE_RELEASE_REQUIRES_ROTATED_CYCLE")
    proof = validate_seal(read_json(proof_path), RESTORED)
    restored = proof["restored"]
    rid = repository_id(backend)
    if (proof["receipt_sha256"] != receipt["document_sha256"] or proof["repository_id"] != rid
            or receipt["repository_id"] != rid or restored["head"] != prior
            or restored["status"] != "PASS" or restored["integrity"] != "PASS"
            or restored["foreign_keys"] != "PASS"):
        raise RecoveryError("V5_BASELINE_RELEASE_INDEPENDENT_RESTORE_NOT_PROVEN")
    with epoch_lock(epoch.lock), read_database(epoch.database) as db, read_database(epoch.log) as log:
        live = head(db)
        manifest, entries, pending = epoch.verified_chain(log)
        if pending or live != (entries[-1][1] if entries else manifest["head"]):
            raise RecoveryError("V5_BASELINE_RELEASE_ACTIVE_CYCLE_UNRESOLVED")
        ready = validate_seal(read_json(safe_path(epoch.generation / "ready.json")), READY)
        rotation = validate_seal(read_json(safe_path(epoch.generation / "intent.json")), INTENT)
        if (ready["prior_head"] != prior or ready["next_head"] != manifest["head"]
                or ready["repository_id"] != rid or epoch.generation.name != live["epoch_id"]
                or rotation["predecessor_receipt_hash"] != receipt["document_sha256"]
                or rotation["prior_head"] != prior or rotation["next_head"] != manifest["head"]
                or rotation["repository_id"] != rid):
            raise RecoveryError("V5_BASELINE_RELEASE_PREDECESSOR_NOT_BOUND")
        require_file(epoch.base, manifest["sha256"])
        stage = safe_path(old_root / "baseline" / "baseline.sqlite3", file=False)
        audit = old_root / "archive"
        intent = seal({"contract": "STORAGE_V5_LOCAL_BASELINE_RELEASE_V1", "status": "PASS",
                       "receipt_sha256": receipt["document_sha256"], "proof_sha256": proof["document_sha256"],
                       "active_epoch_id": live["epoch_id"], "released_sha256": receipt["baseline_sha256"],
                       "released_bytes": receipt["baseline_bytes"]})
        pending_path = audit / "local-baseline-release-intent.json"
        done_path = audit / "local-baseline-released.json"
        if done_path.exists():
            if read_json(safe_path(done_path)) != intent or stage.exists():
                raise RecoveryError("V5_BASELINE_RELEASE_RECEIPT_MISMATCH")
            return intent
        if stage.exists():
            require_file(stage, receipt["baseline_sha256"])
        elif not pending_path.exists():
            raise RecoveryError("V5_BASELINE_RELEASE_FILE_MISSING")
        for component in ("baseline", "journal"):
            checked = backend.verify_snapshot(receipt[f"{component}_snapshot_id"])
            if checked["status"] != "SNAPSHOT_VERIFIED" or checked["file_count"] != 1:
                raise RecoveryError("V5_BASELINE_RELEASE_ARCHIVE_NOT_VERIFIED")
        write_immutable(pending_path, intent)
        stage.unlink(missing_ok=True)
        write_immutable(done_path, intent)
        return intent


def _verified_cycle(epoch, selected_epoch_id):
    """Follow committed handoffs from the live HEAD to a retained cycle."""
    from .storage_v5_rotation import INTENT, READY
    from .storage_v51_lifecycle import CLOSED, PREVIEW, RELEASED

    if selected_epoch_id is not None and not re.fullmatch(r"[0-9a-f]{32}", selected_epoch_id):
        raise RecoveryError("V5_RETENTION_EPOCH_ID_INVALID")
    with read_database(epoch.database) as db:
        witness = head(db)
    generation = epoch.generation
    visited = set()
    closed_hash = None
    while True:
        if witness["epoch_id"] in visited:
            raise RecoveryError("V5_RETENTION_CYCLE_LOOP")
        visited.add(witness["epoch_id"])
        archive = generation / "archive"
        journal = safe_path(generation / "journal.sqlite3", file=False)
        closure = None
        if closed_hash:
            closure = validate_seal(read_json(safe_path(archive / f"closed-cycle-{witness['sequence']}.json")), CLOSED)
            if closure["document_sha256"] != closed_hash or closure["tip"] != witness:
                raise RecoveryError("V51_CLOSED_CYCLE_LINK_MISMATCH")
        if journal.is_file():
            with read_database(safe_path(journal)) as log:
                baseline, entries, pending = epoch.verified_chain(log)
            checkpoints = [baseline["head"], *(checkpoint for _, checkpoint in entries)]
        else:
            if closure is None:
                raise RecoveryError("V51_CLOSED_CYCLE_LINK_MISSING")
            intent = validate_seal(read_json(safe_path(archive / "local-journal-release-intent.json")), PREVIEW)
            if intent["closed_cycle_hash"] != closed_hash or intent["tip"] != witness:
                raise RecoveryError("V51_CLOSED_CYCLE_LINK_MISMATCH")
            finished = archive / "local-journal-released.json"
            if finished.exists():
                done = validate_seal(read_json(safe_path(finished)), RELEASED)
                if done["preview_hash"] != intent["document_sha256"]:
                    raise RecoveryError("V51_LOCAL_RELEASE_RECEIPT_MISMATCH")
            baseline, checkpoints, pending = closure["baseline"], closure["checkpoints"], None
        if pending or checkpoints[-1] != witness:
            raise RecoveryError("V5_RETENTION_ACTIVE_CHAIN_UNRESOLVED")
        if selected_epoch_id in {None, witness["epoch_id"]}:
            return safe_path(generation / "archive", file=False), baseline, checkpoints
        previous = baseline.get("previous")
        if previous is None:
            raise RecoveryError("V5_RETENTION_EPOCH_NOT_ON_ROTATION_CHAIN")
        ready = validate_seal(read_json(safe_path(generation / "ready.json")), READY)
        rotation = validate_seal(read_json(safe_path(generation / "intent.json")), INTENT)
        if (ready["prior_head"] != previous or ready["next_head"] != baseline["head"]
                or rotation["prior_head"] != previous or rotation["next_head"] != baseline["head"]
                or rotation["repository_id"] != ready["repository_id"]
                or rotation.get("closed_cycle_hash") != ready.get("closed_cycle_hash")
                or not re.fullmatch(r"[0-9a-f]{32}", previous["epoch_id"])):
            raise RecoveryError("V5_RETENTION_ROTATION_HANDOFF_MISMATCH")
        generation = safe_path(epoch.root / "cycles" / previous["epoch_id"], file=False)
        if not generation.exists():
            generation = epoch.root
        tail = safe_path(generation / "archive" / f"receipt-{previous['sequence']}.json")
        retained = validate_seal(read_json(tail), ARCHIVED)
        if (retained["tip"] != previous or retained["repository_id"] != rotation["repository_id"]
                or retained["document_sha256"] != rotation["predecessor_receipt_hash"]):
            raise RecoveryError("V5_RETENTION_PREDECESSOR_NOT_BOUND")
        witness = previous
        closed_hash = rotation.get("closed_cycle_hash")


def plan(epoch, proof_files, *, daily=7, weekly=4, monthly=12, epoch_id=None):
    with epoch_lock(epoch.lock):
        archive, baseline, checkpoints = _verified_cycle(epoch, epoch_id)
        return _plan_locked(epoch, archive, baseline, checkpoints, proof_files,
                            daily=daily, weekly=weekly, monthly=monthly)


def _plan_locked(epoch, archive, baseline, checkpoints, proof_files, *, daily, weekly, monthly):
    if any(type(value) is not int or value < 0 for value in (daily, weekly, monthly)):
        raise RecoveryError("V5_RETENTION_COUNTS_INVALID")
    points = []
    unavailable = []
    for path in sorted(archive.glob("receipt-*.json")):
        item = validate_seal(read_json(safe_path(path)), ARCHIVED)
        sequence = item["tip"]["sequence"]
        if path.name != f"receipt-{sequence}.json":
            raise RecoveryError("V5_RETENTION_RECEIPT_FILENAME_MISMATCH")
        if (sequence not in range(len(checkpoints)) or item["tip"] != checkpoints[sequence]
                or item["baseline_id"] != baseline["baseline_id"]
                or item["baseline_sha256"] != baseline["sha256"]):
            raise RecoveryError("V5_RETENTION_RECEIPT_NOT_ON_ACTIVE_CHAIN")
        if (archive / f"retired-{sequence}.json").exists():
            retired = validate_seal(read_json(safe_path(archive / f"retired-{sequence}.json")), "STORAGE_V5_RETIRED_V1")
            if retired["journal_snapshot_id"] != item["journal_snapshot_id"]:
                raise RecoveryError("V5_RETENTION_MARKER_MISMATCH")
            continue
        if (epoch.root / "retention-v52").is_dir():
            from .storage_v52_retention import StorageRetentionCoordinator

            retired_snapshots = StorageRetentionCoordinator(epoch, None)._finished(item["repository_id"])
            if retired_snapshots.intersection(item[key] for key in ("baseline_snapshot_id", "journal_snapshot_id")):
                unavailable.append({"sequence": sequence, "reason": "V52_ARCHIVE_PATH_RETIRED"})
                continue
        points.append((item, path))
    points.sort(key=lambda item: item[0]["tip"]["sequence"], reverse=True)
    verified = set()
    for proof_file in proof_files:
        proof_file = safe_path(proof_file)
        if not proof_file.is_relative_to(epoch.scratch):
            raise RecoveryError("V5_RETENTION_PROOF_OUTSIDE_SCOPE")
        proof = validate_seal(read_json(proof_file), RESTORED)
        restored = proof["restored"]
        if restored.get("status") == restored.get("integrity") == restored.get("foreign_keys") == "PASS":
            verified.add((proof["receipt_sha256"], proof["repository_id"], restored["head"]["journal_hash"]))
    keep = set()
    periods = [{"limit": daily, "seen": set()}, {"limit": weekly, "seen": set()},
               {"limit": monthly, "seen": set()}]
    for receipt, path in points:
        if "tip_time" not in receipt:
            keep.add(path)
            continue
        instant = datetime.fromisoformat(receipt["tip_time"])
        keys = (instant.date(), instant.isocalendar()[:2], (instant.year, instant.month))
        for period, key in zip(periods, keys, strict=True):
            if key not in period["seen"] and len(period["seen"]) < period["limit"]:
                period["seen"].add(key)
                keep.add(path)

    eligible = []
    held = []
    latest = points[0][0] if points else None
    has_alternative = latest and (
        latest["document_sha256"], latest["repository_id"], latest["tip"]["journal_hash"]
    ) in verified
    for receipt, path in points:
        item = {"path": str(path), "sequence": receipt["tip"]["sequence"],
                "journal_snapshot_id": receipt["journal_snapshot_id"]}
        hold_path = archive / f"hold-{item['sequence']}.json"
        if hold_path.exists():
            hold = validate_seal(read_json(safe_path(hold_path)), "STORAGE_V5_RETENTION_HOLD_V1")
            if hold["receipt_sha256"] != receipt["document_sha256"] or hold["tip"] != receipt["tip"]:
                raise RecoveryError("V5_RETENTION_HOLD_MISMATCH")
            reason = "MANUAL_HOLD"
        elif receipt == latest or path in keep:
            reason = "RETAINED_RECOVERY_POINT"
        elif not has_alternative or any(receipt[field] != latest[field]
                                          for field in ("baseline_id", "repository_id", "baseline_snapshot_id")):
            reason = "INDEPENDENT_ALTERNATIVE_NOT_PROVEN"
        else:
            # Immutable historical or human task references must be adjudicated
            # separately before execution. Shared baselines are never candidates.
            eligible.append({**item, "requires_reference_clearance": True,
                             "alternative_receipt_sha256": latest["document_sha256"]})
            continue
        held.append({**item, "reason": reason})
    return seal({"status": "PASS", "preview_only": True, "epoch_id": baseline["head"]["epoch_id"],
                 "policy": {"daily": daily, "weekly": weekly, "monthly": monthly},
                 "candidates": eligible, "held": held, **({"unavailable_receipts": unavailable} if unavailable else {})})


def hold_recovery_point(epoch, sequence, authorization_reference, *, epoch_id=None):
    if (type(sequence) is not int or sequence < 0 or not isinstance(authorization_reference, str)
            or not authorization_reference.strip()):
        raise RecoveryError("V5_RETENTION_HOLD_PARAMETERS_INVALID")
    with epoch_lock(epoch.lock):
        archive, baseline, checkpoints = _verified_cycle(epoch, epoch_id)
        summary = _plan_locked(epoch, archive, baseline, checkpoints, (), daily=7, weekly=4, monthly=12)
        if not any(item["sequence"] == sequence for item in (*summary["held"], *summary["candidates"])):
            raise RecoveryError("V5_RETENTION_HOLD_REQUIRES_RETAINED_RECEIPT")
        receipt = validate_seal(read_json(safe_path(archive / f"receipt-{sequence}.json")), ARCHIVED)
        hold = seal({"contract": "STORAGE_V5_RETENTION_HOLD_V1", "status": "PASS",
                     "authorization_reference": authorization_reference,
                     "receipt_sha256": receipt["document_sha256"], "tip": receipt["tip"]})
        write_immutable(archive / f"hold-{sequence}.json", hold)
        return hold


def retire(epoch, backend, clearance, proof_files, *, daily=7, weekly=4, monthly=12, epoch_id=None):
    """Explicitly retire one previewed journal snapshot in an isolated scope."""
    if (epoch.root / "retention-v52").is_dir():
        raise RecoveryError("V52_REPOSITORY_WIDE_CLEARANCE_REQUIRED")
    clearance = validate_seal(clearance, "STORAGE_V5_RETIREMENT_CLEARANCE_V1")
    sequence = clearance["sequence"]
    snapshot_id = clearance["journal_snapshot_id"]
    if (type(sequence) is not int or sequence < 0 or type(clearance["business_reference_count"]) is not int
            or clearance["business_reference_count"] != 0 or clearance.get("holds_cleared") is not True
            or not isinstance(clearance.get("authorization_reference"), str)
            or not clearance["authorization_reference"].strip()):
        raise RecoveryError("V5_RETIREMENT_CLEARANCE_INCOMPLETE")
    rid = repository_id(backend)
    with epoch_lock(epoch.lock):
        archive, baseline, checkpoints = _verified_cycle(epoch, epoch_id)
        finished = archive / f"retired-{sequence}.json"
        if finished.exists():
            result = validate_seal(read_json(safe_path(finished)), "STORAGE_V5_RETIRED_V1")
            if result["clearance_hash"] != clearance["document_sha256"] or result["repository_id"] != rid:
                raise RecoveryError("V5_RETIREMENT_FINISHED_CLEARANCE_MISMATCH")
            return result
        fresh = _plan_locked(epoch, archive, baseline, checkpoints, proof_files,
                             daily=daily, weekly=weekly, monthly=monthly)
        if fresh["document_sha256"] != clearance["preview_hash"]:
            raise RecoveryError("V5_RETIREMENT_PREVIEW_EXPIRED")
        candidate = next((item for item in fresh["candidates"]
                          if item["sequence"] == sequence and item["journal_snapshot_id"] == snapshot_id), None)
        if not candidate:
            raise RecoveryError("V5_RETIREMENT_SNAPSHOT_NOT_ELIGIBLE")
        receipts = [validate_seal(read_json(safe_path(path)), ARCHIVED)
                    for path in archive.glob("receipt-*.json")]
        old = next(item for item in receipts if item["tip"]["sequence"] == sequence)
        alternate = next((item for item in receipts
                          if item["document_sha256"] == candidate["alternative_receipt_sha256"]), None)
        if not alternate or alternate["repository_id"] != rid or alternate["journal_snapshot_id"] == snapshot_id:
            raise RecoveryError("V5_RETIREMENT_ALTERNATIVE_NOT_AVAILABLE")
        for component in ("baseline", "journal"):
            verified = backend.verify_snapshot(alternate[f"{component}_snapshot_id"])
            if verified["status"] != "SNAPSHOT_VERIFIED" or verified["file_count"] != 1:
                raise RecoveryError("V5_RETIREMENT_ALTERNATIVE_NOT_VERIFIED")
        intent_path = archive / f"retire-{sequence}.json"
        intent = seal({"contract": "STORAGE_V5_RETIREMENT_INTENT_V1", "repository_id": rid,
                       "clearance_hash": clearance["document_sha256"], "journal_snapshot_id": snapshot_id})
        # These are V5-owned stage files. Preserve archive controls and all
        # historical asset evidence, removing only the bound temporary payload.
        stage = safe_path(archive / f"prefix-{sequence}" / "journal.sqlite3", file=False)
        control_path = archive / f"prefix-{sequence}.json"
        control = validate_seal(read_json(safe_path(control_path)), STAGED)
        if (control["tip"] != old["tip"] or control["repository_id"] != rid
                or control["journal_sha256"] != old["journal_sha256"]):
            raise RecoveryError("V5_RETIREMENT_LOCAL_STAGE_NOT_BOUND")
        if stage.exists():
            require_file(stage, old["journal_sha256"])
        elif not intent_path.exists():
            from .storage_v51_lifecycle import PREVIEW, RELEASED

            release = validate_seal(read_json(safe_path(archive / "local-journal-released.json")), RELEASED)
            preview = validate_seal(read_json(safe_path(archive / "local-journal-release-intent.json")), PREVIEW)
            if (release["preview_hash"] != preview["document_sha256"]
                    or not any(item["sequence"] == sequence and item["sha256"] == old["journal_sha256"]
                               for item in preview["prefix_stages"])):
                raise RecoveryError("V5_RETIREMENT_STAGE_MISSING")
        present = any(item["snapshot_id"] == snapshot_id for item in backend.list_snapshots())
        if not present and not intent_path.exists():
            raise RecoveryError("V5_RETIREMENT_UNKNOWN_DELETION")
        write_immutable(intent_path, intent)
        if present:
            backend.delete_verified_v5_journal_snapshot(snapshot_id)
        stage.unlink(missing_ok=True)
        result = seal({"contract": "STORAGE_V5_RETIRED_V1", "status": "PASS",
                       "journal_snapshot_id": snapshot_id, "repository_id": rid,
                       "clearance_hash": clearance["document_sha256"],
                       "local_stage_released": True,
                       "alternative_receipt_hash": alternate["document_sha256"]})
        write_immutable(finished, result)
        return result
