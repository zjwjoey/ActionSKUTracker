"""Repository-wide retention for an explicitly isolated V5 candidate."""
from datetime import datetime, timezone
import re

from .backup_sets import digest, read_json, safe_path, seal, validate_seal, write_immutable
from .storage_foundation import read_database, sha256_file
from .storage_v5_archive import ARCHIVED, RESTORED, repository_id
from .storage_v5_epoch import RecoveryError, epoch_lock, head
from .storage_v5_retention import _verified_cycle
from .storage_v5_rotation import READY
from .storage_v51_index import segment_path, segments

PREVIEW = "STORAGE_V52_RETENTION_PREVIEW_V1"
CLEARANCE = "STORAGE_V52_RETENTION_CLEARANCE_V1"
INTENT = "STORAGE_V52_RETENTION_INTENT_V1"
RETIRED = "STORAGE_V52_RETIRED_V1"
COMPLETED = "STORAGE_V52_RETIREMENT_COMPLETED_V1"
SYSTEM_PIN = "action-backup-retention"
HASH = re.compile(r"[0-9a-f]{64}")
SNAPSHOT = re.compile(r"[0-9a-f]{32}")


def point_id(state):
    return f"{state['epoch_id']}:{state['sequence']}"


def _read(path, contract):
    return validate_seal(read_json(safe_path(path)), contract)


def _business_times(db, checkpoint_states):
    if not db.execute("SELECT 1 FROM main.sqlite_schema WHERE type='table' AND name='commit_batches'").fetchone():
        return {}
    commits = {state["business_commit"] for state in checkpoint_states if state["business_commit"]}
    result = {}
    for commit in sorted(commits):
        row = db.execute("SELECT committed_at FROM main.commit_batches WHERE commit_id=?", (commit,)).fetchone()
        if row:
            instant = datetime.fromisoformat(row[0])
            if instant.tzinfo is None:
                raise RecoveryError("V52_RETENTION_BUSINESS_TIME_WITHOUT_ZONE")
            result[commit] = instant.astimezone(timezone.utc).isoformat()
    return result


def _period_representatives(points, counts):
    seen = [set() for _ in counts]
    retained = set()
    ranked = sorted(points.items(), key=lambda pair: (pair[1]["business_time"] or "",
                    pair[1]["cycle_order"], pair[1]["head"]["sequence"]), reverse=True)
    for key, point in ranked:
        if not point["business_time"] or not point["paths"]:
            continue
        instant = datetime.fromisoformat(point["business_time"])
        buckets = (instant.date(), instant.isocalendar()[:2], (instant.year, instant.month))
        for bucket, previous, limit in zip(buckets, seen, counts, strict=True):
            if bucket not in previous and len(previous) < limit:
                previous.add(bucket)
                retained.add(key)
    return retained


class StorageRetentionCoordinator:
    """Bind actual native snapshot inventory to durable recovery witnesses."""

    def __init__(self, epoch, backend, *, daily=7, weekly=4, monthly=12):
        if any(type(limit) is not int or limit < 1 for limit in (daily, weekly, monthly)):
            raise RecoveryError("V52_RETENTION_COUNTS_INVALID")
        self.epoch = epoch
        self.backend = backend
        self.counts = (daily, weekly, monthly)
        self.audit = safe_path(epoch.root / "retention-v52", file=False)

    def _inventory(self):
        result = {}
        for item in self.backend.list_snapshots():
            sid = item["snapshot_id"]
            if sid in result or not SNAPSHOT.fullmatch(sid) or not isinstance(item["pins"], list):
                raise RecoveryError("V52_RETENTION_INVENTORY_INVALID")
            result[sid] = {key: item[key] for key in (
                "snapshot_id", "backup_set_id", "root_object_id", "source_sha256",
                "incomplete", "logical_bytes", "file_count", "started_at", "finished_at")}
            result[sid]["pins"] = sorted(item["pins"])
        return result

    def _graph(self, repository, inventory, retired):
        epoch = self.epoch
        points, references, evidence, schema_boundaries = {}, {}, {}, set()
        with read_database(epoch.database) as db:
            active = head(db)
            selected = active["epoch_id"]
            first_manifest = None
            visited = set()
            while selected is not None:
                if selected in visited:
                    raise RecoveryError("V52_RETENTION_CYCLE_LOOP")
                order = len(visited)
                visited.add(selected)
                archive, manifest, checkpoints = _verified_cycle(epoch, selected)
                if first_manifest is None:
                    first_manifest = manifest
                evidence[f"cycle:{selected}"] = digest([manifest, checkpoints])
                ready = archive.parent / "ready.json"
                if ready.is_file():
                    rotation = _read(ready, READY)
                    evidence[f"rotation:{selected}"] = rotation["document_sha256"]
                    if rotation.get("schema_migration") or rotation["prior_head"]["schema_hash"] != rotation["next_head"]["schema_hash"]:
                        schema_boundaries.update(point_id(rotation[field]) for field in ("prior_head", "next_head"))
                cycles = []
                for path in sorted(archive.glob("receipt-*.json")):
                    receipt = _read(path, ARCHIVED)
                    state = receipt["tip"]
                    seq = state["sequence"]
                    if (type(seq) is not int or not 0 <= seq < len(checkpoints) or checkpoints[seq] != state
                            or path.name != f"receipt-{seq}.json" or receipt["repository_id"] != repository
                            or receipt["baseline_id"] != manifest["baseline_id"]
                            or receipt["baseline_sha256"] != manifest["sha256"]
                            or receipt.get("status") != "KOPIA_CONTENT_VERIFIED"):
                        raise RecoveryError("V52_RETENTION_RECEIPT_NOT_ON_CHAIN")
                    receipt_hash = receipt["document_sha256"]
                    evidence[f"archive:{selected}:{seq}"] = receipt_hash
                    hold = archive / f"hold-{seq}.json"
                    if hold.is_file():
                        document = _read(hold, "STORAGE_V5_RETENTION_HOLD_V1")
                        if document["receipt_sha256"] != receipt_hash or document["tip"] != state:
                            raise RecoveryError("V52_RETENTION_HOLD_BINDING_INVALID")
                        evidence[f"hold:{selected}:{seq}"] = document["document_sha256"]
                    pairs = ((receipt["baseline_snapshot_id"], f"v5-base-{selected}", "baseline"),
                             (receipt["journal_snapshot_id"], f"v5-journal-{selected}-{seq}", "journal"))
                    for sid, tag, kind in pairs:
                        self._require_asset(inventory, retired, sid, tag)
                        entry = references.setdefault(sid, {"kind": kind, "backup_set_id": tag, "points": []})
                        if (entry["kind"], entry["backup_set_id"]) != (kind, tag):
                            raise RecoveryError("V52_RETENTION_ASSET_CONFLICT")
                    dependencies = [sid for sid, _, _ in pairs]
                    if not retired.intersection(dependencies):
                        cycles.append({"receipt": receipt_hash, "snapshots": dependencies, "through": seq})
                for state in checkpoints:
                    key = point_id(state)
                    paths = [path for path in cycles if path["through"] >= state["sequence"]]
                    points[key] = {"head": state, "paths": paths, "cycle_order": -order,
                                   "business_time": None}
                    for path in paths:
                        for sid in path["snapshots"]:
                            references[sid]["points"].append(key)
                previous = manifest.get("previous")
                selected = previous["epoch_id"] if previous is not None else None
            times = _business_times(db, [point["head"] for point in points.values()])
        for point in points.values():
            point["business_time"] = times.get(point["head"]["business_commit"])
        indices = {}
        index_head = first_manifest.get("operation_index")
        for entry in segments(epoch.root, index_head, active["database_id"]):
            index = entry["document_sha256"]
            receipt = _read(epoch.root / "operation-index-receipts" / f"{index}.json",
                            "STORAGE_V51_OPERATION_ARCHIVE_V1")
            sid = receipt["snapshot_id"]
            if (receipt["repository_id"] != repository or receipt["operation_index"] != index
                    or receipt["file_sha256"] != sha256_file(segment_path(epoch.root, index)) or sid in references):
                raise RecoveryError("V52_RETENTION_INDEX_BINDING_INVALID")
            self._require_asset(inventory, retired, sid, f"v51-index-{index}", permanent=True)
            indices[sid] = receipt["document_sha256"]
        return active, points, references, evidence, schema_boundaries, indices

    @staticmethod
    def _require_asset(inventory, retired, sid, tag, *, permanent=False):
        if sid in retired and not permanent:
            if sid in inventory:
                raise RecoveryError("V52_RETIRED_SNAPSHOT_REAPPEARED")
            return
        item = inventory.get(sid)
        if not item or item["backup_set_id"] != tag or item["incomplete"] or item["file_count"] != 1:
            raise RecoveryError("V52_RETENTION_DEPENDENCY_MISSING_OR_UNVERIFIED")

    def _proofs(self, files, repository, points):
        result = {}
        for path in files:
            path = safe_path(path)
            if not path.is_relative_to(self.epoch.scratch) or path.is_relative_to(self.epoch.root):
                raise RecoveryError("V52_RETENTION_RESTORE_PROOF_NOT_INDEPENDENT")
            proof = _read(path, RESTORED)
            restored = proof["restored"]
            key = point_id(restored["head"])
            if key not in points:
                continue
            point = points[key]
            if (proof["repository_id"] != repository or restored["head"] != point["head"]
                    or any(restored.get(field) != "PASS" for field in ("status", "integrity", "foreign_keys"))):
                raise RecoveryError("V52_RETENTION_RESTORE_PROOF_INVALID")
            proof_id = proof["document_sha256"]
            proof_paths = result.setdefault(key, {})
            receipt = proof["receipt_sha256"]
            proof_paths[receipt] = min(proof_id, proof_paths.get(receipt, proof_id))
        return result

    def _finished(self, repository):
        result = set()
        for path in self.audit.glob("*/retired-*.json"):
            receipt = _read(path, RETIRED)
            sid = receipt["snapshot_id"]
            intent = _read(path.with_name(f"intent-{sid}.json"), INTENT)
            if (not SNAPSHOT.fullmatch(sid) or path.name != f"retired-{sid}.json"
                    or intent["snapshot_id"] != sid or receipt["intent"] != intent["document_sha256"]
                    or receipt["repository_id"] != repository or intent["repository_id"] != repository):
                raise RecoveryError("V52_RETIREMENT_RECEIPT_INVALID")
            result.add(sid)
        return result

    def _plan(self, repository, inventory, retired, proof_files):
        active, points, references, evidence, schema, indices = self._graph(repository, inventory, retired)
        proofs = self._proofs(proof_files, repository, points)
        chosen = _period_representatives(points, self.counts)
        keep = {sid: ["OPERATION_INDEX"] for sid in indices}
        for sid, item in inventory.items():
            if sid not in references and sid not in indices:
                keep[sid] = ["UNCLASSIFIED_OR_INCOMPLETE"]
            if any(pin != SYSTEM_PIN for pin in item["pins"]):
                keep.setdefault(sid, []).append("NATIVE_HOLD")
        # Until an explicit graph accounts for every complete asset, it could
        # be a business reference to a bound recovery chain.
        unknown = [sid for sid, item in inventory.items()
                   if sid not in references and sid not in indices and not item["incomplete"]]
        blockers = ["UNKNOWN_COMPLETE_SNAPSHOT"] if unknown else []
        if not points[point_id(active)]["paths"]:
            blockers.append("ACTIVE_HEAD_NOT_ARCHIVED")
        native_holds = {sid for sid, reasons in keep.items() if "NATIVE_HOLD" in reasons}
        protected = {}
        for key, point in points.items():
            reasons = []
            for path in point["paths"]:
                if native_holds.intersection(path["snapshots"]):
                    for sid in path["snapshots"]:
                        keep.setdefault(sid, []).append("NATIVE_HOLD_DEPENDENCY")
            if point["head"]["epoch_id"] == active["epoch_id"]:
                reasons.append("ACTIVE_EPOCH")
            if key in schema:
                reasons.append("SCHEMA_BOUNDARY")
            if key in chosen:
                reasons.append("BUSINESS_TIME_POLICY")
            if f"hold:{key}" in evidence:
                reasons.append("MANUAL_HOLD")
            if point["business_time"] is None:
                reasons.append("BUSINESS_TIME_UNAVAILABLE")
            if not reasons:
                continue
            protected[key] = reasons
            available = point["paths"]
            verified = [path for path in available if path["receipt"] in proofs.get(key, {})]
            if "ACTIVE_EPOCH" in reasons:
                selected_paths = available
            elif verified:
                selected_paths = [max(verified, key=lambda item: item["through"])]
            else:
                selected_paths = available
                if not available and set(reasons) & {"SCHEMA_BOUNDARY", "MANUAL_HOLD", "BUSINESS_TIME_POLICY"}:
                    blockers.append(f"PROTECTED_POINT_WITHOUT_PATH:{key}")
                if available and set(reasons) & {"SCHEMA_BOUNDARY", "MANUAL_HOLD", "BUSINESS_TIME_POLICY"}:
                    blockers.append(f"INDEPENDENT_RESTORE_MISSING:{key}")
            for path in selected_paths:
                for sid in path["snapshots"]:
                    keep.setdefault(sid, []).extend(reasons)
                if path in verified:
                    evidence[f"proof:{key}:{path['receipt']}"] = proofs[key][path["receipt"]]
        candidates = [] if blockers else sorted(set(inventory) - keep.keys())
        affected = {key: [path["receipt"] for path in point["paths"]
                          if set(path["snapshots"]).isdisjoint(candidates)] for key, point in points.items()}
        return seal({"contract": PREVIEW, "repository_id": repository, "active_head": active,
                     "counts": {"snapshots": len(inventory), "kept_snapshots": len(inventory) - len(candidates),
                                "available_points": sum(bool(point["paths"]) for point in points.values()),
                                "manual_holds": sum(field.startswith("hold:") for field in evidence),
                                "candidate_snapshots": len(candidates)},
                     "policy": dict(zip(("daily", "weekly", "monthly"), self.counts, strict=True)),
                     "snapshot_inventory": inventory, "evidence": evidence, "index_snapshots": indices,
                     "points": points, "protected_points": protected, "keep": {sid: sorted(set(reason)) for sid, reason in keep.items()},
                     "blockers": sorted(blockers), "candidate_ids": candidates,
                     "reasons": {sid: "NO_RETAINED_RECOVERY_PATH_REQUIRES_SNAPSHOT" for sid in candidates},
                     "post_retire_unavailable_points": sorted(key for key, paths in affected.items()
                                                               if not paths and points[key]["paths"]),
                     "estimated_reclaimable_physical_bytes": None,
                     "capacity_reclaim_credit_bytes": 0})

    def preview(self, proof_files=()):
        with epoch_lock(self.epoch.lock):
            rid = repository_id(self.backend)
            plan = self._plan(rid, self._inventory(), self._finished(rid), proof_files)
            write_immutable(self.audit / plan["document_sha256"] / "preview.json", plan)
            return plan

    def retire(self, clearance, proof_files=(), *, failpoint=lambda stage: None):
        clearance = validate_seal(clearance, CLEARANCE)
        plan_hash = clearance["preview_hash"]
        if (not isinstance(plan_hash, str) or not HASH.fullmatch(plan_hash)
                or not isinstance(clearance.get("authorization_reference"), str)
                or not clearance["authorization_reference"].strip()
                or type(clearance.get("business_reference_count")) is not int
                or clearance["business_reference_count"] != 0):
            raise RecoveryError("V52_RETIREMENT_CLEARANCE_INVALID")
        folder = safe_path(self.audit / plan_hash, file=False)
        with epoch_lock(self.epoch.lock):
            rid = repository_id(self.backend)
            plan = _read(folder / "preview.json", PREVIEW)
            if (plan["document_sha256"] != plan_hash or clearance["repository_id"] != rid
                    or plan["repository_id"] != rid or clearance["candidate_ids"] != plan["candidate_ids"]
                    or not plan["candidate_ids"]):
                raise RecoveryError("V52_RETIREMENT_CLEARANCE_MISMATCH")
            finished = folder / "complete.json"
            if finished.is_file():
                result = _read(finished, COMPLETED)
                if result["clearance_hash"] != clearance["document_sha256"] or result["preview_hash"] != plan_hash:
                    raise RecoveryError("V52_RETIREMENT_FINISHED_CLEARANCE_MISMATCH")
                return result
            inventory = self._inventory()
            resume_inventory = dict(inventory)
            retired = self._finished(rid)
            for sid in plan["candidate_ids"]:
                intent_path = folder / f"intent-{sid}.json"
                if not intent_path.is_file():
                    continue
                self._intent(intent_path, rid, clearance, plan_hash, sid)
                if sid not in inventory:
                    resume_inventory[sid] = plan["snapshot_inventory"][sid]
                    retired.discard(sid)
            if self._plan(rid, resume_inventory, retired, proof_files)["document_sha256"] != plan_hash:
                raise RecoveryError("V52_RETIREMENT_PREVIEW_EXPIRED")
            candidates = set(plan["candidate_ids"])
            # Validate before the first delete, including every exact index.
            self._verify(set(inventory) - candidates, inventory)
            for sid in plan["candidate_ids"]:
                intent_path = folder / f"intent-{sid}.json"
                intent = self._intent(intent_path, rid, clearance, plan_hash, sid, create=True)
                if sid in inventory:
                    self.backend.delete_verified_v52_recovery_snapshot(plan["snapshot_inventory"][sid])
                    failpoint("snapshot-deleted-before-receipt")
                write_immutable(folder / f"retired-{sid}.json", seal({"contract": RETIRED,
                                "repository_id": rid, "snapshot_id": sid, "intent": intent["document_sha256"]}))
            after = self._inventory()
            if after != {sid: value for sid, value in inventory.items() if sid not in candidates}:
                raise RecoveryError("V52_RETIREMENT_POST_INVENTORY_MISMATCH")
            self._verify(set(after), after)
            result = seal({"contract": COMPLETED, "status": "PASS", "repository_id": rid,
                           "preview_hash": plan_hash, "clearance_hash": clearance["document_sha256"],
                           "retired_snapshot_ids": plan["candidate_ids"],
                           "unavailable_points": plan["post_retire_unavailable_points"]})
            write_immutable(finished, result)
            return result

    @staticmethod
    def _intent(path, repository, clearance, plan_hash, sid, *, create=False):
        expected = seal({"contract": INTENT, "repository_id": repository, "snapshot_id": sid,
                         "preview_hash": plan_hash, "clearance_hash": clearance["document_sha256"]})
        if create:
            write_immutable(path, expected)
        elif _read(path, INTENT) != expected:
            raise RecoveryError("V52_RETIREMENT_INTENT_MISMATCH")
        return expected

    def _verify(self, snapshot_ids, inventory):
        for sid in sorted(snapshot_ids):
            if inventory[sid]["incomplete"]:
                continue
            result = self.backend.verify_snapshot(sid)
            if result["status"] != "SNAPSHOT_VERIFIED" or result["file_count"] != inventory[sid]["file_count"]:
                raise RecoveryError("V52_RETIREMENT_RETAINED_CONTENT_UNVERIFIED")



def issue_clearance(epoch, preview_hash, authorization_reference):
    if (not isinstance(preview_hash, str) or not HASH.fullmatch(preview_hash)
            or not isinstance(authorization_reference, str) or not authorization_reference.strip()):
        raise RecoveryError("V52_RETIREMENT_CLEARANCE_INVALID")
    folder = safe_path(epoch.root / "retention-v52" / preview_hash, file=False)
    plan = _read(folder / "preview.json", PREVIEW)
    if plan["document_sha256"] != preview_hash or not plan["candidate_ids"] or plan["blockers"]:
        raise RecoveryError("V52_RETIREMENT_CLEARANCE_PREVIEW_BLOCKED")
    document = seal({"contract": CLEARANCE, "preview_hash": preview_hash,
                     "repository_id": plan["repository_id"], "candidate_ids": plan["candidate_ids"],
                     "business_reference_count": 0, "authorization_reference": authorization_reference})
    path = folder / "clearance.json"
    write_immutable(path, document)
    return {"status": "PASS", "clearance": document, "path": str(path)}