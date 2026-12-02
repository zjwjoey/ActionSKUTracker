"""Full Maintenance admission and receipts in an isolated V5 candidate."""
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .backup_sets import digest, read_json, safe_path, seal, validate_seal, write_immutable
from .storage_foundation import read_database
from .storage_v52_fingerprint import CONTRACT, fingerprints_v2
from .storage_v52_retention import point_id
from .storage_v5_archive import ARCHIVED, RESTORED, pending_prefix_sequences, require_file, restore_archived
from .storage_v5_capacity import Budget, CapacityExceeded, measure
from .storage_v5_epoch import Epoch, RecoveryError, epoch_lock

MIB = 1024**2
MARGIN = 512 * MIB
IN_FLIGHT = 128 * MIB
SESSION_RESERVATION = 192 * MIB


class StorageMaintenanceManager:
    def __init__(self, epoch, backend, retention, *, proof_files=()):
        self.epoch = epoch
        self.backend = backend
        self.retention = retention
        self.proof_files = tuple(proof_files)

    def run(self, *, native_defaults=False):
        from .storage_v5_cli import inspect_epoch

        epoch = self.epoch
        if epoch.budget is None or self.retention.epoch is not epoch or self.retention.backend is not self.backend:
            raise RecoveryError("V52_MAINTENANCE_ISOLATED_BUDGET_REQUIRED")
        repository = Path(self.backend.config.repository_path)
        if not repository.is_relative_to(epoch.scratch) or repository == epoch.scratch:
            raise RecoveryError("V52_MAINTENANCE_REPOSITORY_OUTSIDE_SCOPE")
        if not self.backend.workspace.is_relative_to(epoch.scratch):
            raise RecoveryError("V52_MAINTENANCE_CACHE_OUTSIDE_SCOPE")

        # Lower effective ceiling preserves the headroom in addition to the
        # scope budget. Every sibling writer uses the same capacity.lock.
        budget = Budget(epoch.scratch, limit=min(9_500_000_000, epoch.budget.limit - MARGIN))
        reading = budget.inspect()
        runway = min(budget.limit - reading["charged_bytes"], reading["volume_free_bytes"] - MARGIN)
        if runway < SESSION_RESERVATION + IN_FLIGHT:
            raise CapacityExceeded("V52_MAINTENANCE_INSUFFICIENT_HEADROOM", reading)
        with budget.admit(peak=runway, final=runway) as lease, epoch_lock(epoch.scratch / "maintenance.lock"):
            status = inspect_epoch(epoch)
            if (status["state"] != "CURRENT" or status["unarchived_transactions"]
                    or status["last_archived_sequence"] is None or pending_prefix_sequences(epoch)):
                raise RecoveryError("V52_MAINTENANCE_ACTIVE_CHAIN_UNRESOLVED")
            for intent in (epoch.root / "cycles").glob("*/intent.json"):
                if not intent.with_name("ready.json").is_file():
                    raise RecoveryError("V52_MAINTENANCE_ROTATION_UNFINISHED")

            def probe():
                lease.check(additional=IN_FLIGHT)
                if lease.current["volume_free_bytes"] < MARGIN + IN_FLIGHT:
                    raise CapacityExceeded("V52_MAINTENANCE_VOLUME_MARGIN", lease.current)

            probe()
            self.backend.connect()
            plan = self.retention.preview(self.proof_files)
            if plan["blockers"] or plan["active_head"] != status["database_head"] or plan["candidate_ids"]:
                raise RecoveryError("V52_MAINTENANCE_REQUIRES_RESOLVED_RETENTION")
            rid = plan["repository_id"]
            required = {sid: entry for sid, entry in plan["snapshot_inventory"].items() if not entry["incomplete"]}
            if not required:
                raise RecoveryError("V52_MAINTENANCE_REQUIRES_VERIFIED_SNAPSHOTS")

            checks = self._restore_checks(plan)
            restore_peak = max((receipt["baseline_bytes"] + receipt["journal_bytes"] + 96 * MIB + IN_FLIGHT
                                for _checkpoint, receipt, _expected in checks.values()), default=0)
            if restore_peak:
                lease.check(additional=restore_peak)
            run_id = uuid4().hex
            folder = epoch.root / "maintenance-v52" / run_id
            before = measure(repository)
            started = seal({"contract": "STORAGE_V52_MAINTENANCE_STARTED_V1",
                            "repository_id": rid, "retention_preview_sha256": plan["document_sha256"],
                            "head": plan["active_head"], "time": datetime.now(timezone.utc).isoformat(),
                            "admitted_peak_bytes": lease.admission["projected_peak_bytes"],
                            "stop_before_bytes": lease.admission["projected_peak_bytes"] - IN_FLIGHT,
                            "rewrite_ceiling_bytes": runway, "restore_peak_reservation_bytes": restore_peak,
                            "in_flight_bytes": IN_FLIGHT,
                            "safety_margin_bytes": MARGIN, "snapshot_ids": sorted(required),
                            "native_defaults": native_defaults, "repository_before": vars(before)})
            write_immutable(folder / "started.json", started)
            current_probe = self.backend.snapshot_capacity_probe
            self.backend.snapshot_capacity_probe = probe
            try:
                result = self.backend.full_maintenance(native_defaults=native_defaults)
                after_inventory = self.retention._inventory()
                if required != {sid: file for sid, file in after_inventory.items() if not file["incomplete"]}:
                    raise RecoveryError("V52_MAINTENANCE_SNAPSHOT_INVENTORY_CHANGED")
                probe()
                verified = self._verify_retained(checks, lease, run_id)
                after = measure(repository)
                session = measure(self.backend.workspace)
                cache = self.backend.workspace / "cache"
                temporary = self.backend.workspace / "native-tmp"
                receipt = seal({"contract": "STORAGE_V52_MAINTENANCE_RECEIPT_V1",
                                "status": "PASS", "started_sha256": started["document_sha256"],
                                "repository_id": rid, "head": plan["active_head"],
                                "repository_before": vars(before), "repository_after": vars(after),
                                "session_bytes": vars(session),
                                "cache_bytes": vars(measure(cache)) if cache.is_dir() else None,
                                "temporary_bytes": vars(measure(temporary)) if temporary.is_dir() else None,
                                "reclaimed_physical_bytes": before.physical_bytes - after.physical_bytes,
                                "observed_peak_charged_bytes": lease.observed_peak_bytes,
                                "volume_free_bytes": lease.current["volume_free_bytes"],
                                "finished_at": datetime.now(timezone.utc).isoformat(), "native": result,
                                "independently_restored_points": verified})
                write_immutable(folder / "receipt.json", receipt)
                return receipt
            except Exception as error:
                write_immutable(folder / "failed.json", seal({
                    "contract": "STORAGE_V52_MAINTENANCE_FAILED_V1",
                    "started_sha256": started["document_sha256"], "error_type": type(error).__name__,
                    "reason": str(error), "finished_at": datetime.now(timezone.utc).isoformat()}))
                raise
            finally:
                self.backend.snapshot_capacity_probe = current_probe



    def _restore_checks(self, plan):
        active = point_id(plan["active_head"])
        proofs = {}
        for path in self.proof_files:
            document = validate_seal(read_json(safe_path(path)), RESTORED)
            value = document["restored"].get("fingerprints", {})
            if value.get("fingerprint_contract_version") == CONTRACT:
                proofs[document["document_sha256"]] = value
        archives = {}
        for folder in (self.epoch.root, *(self.epoch.root / "cycles").glob("*")):
            for path in (folder / "archive").glob("receipt-*.json"):
                document = validate_seal(read_json(safe_path(path)), ARCHIVED)
                archives[document["document_sha256"]] = document
        checks = {}
        for key, reasons in plan["protected_points"].items():
            if key != active and not set(reasons) & {"BUSINESS_TIME_POLICY", "SCHEMA_BOUNDARY", "MANUAL_HOLD"}:
                continue
            point = plan["points"][key]
            if key == active:
                with read_database(self.epoch.database) as database:
                    database.execute("BEGIN")
                    expected = fingerprints_v2(database)
                receipt_hash = max(point["paths"], key=lambda path: path["through"])["receipt"]
            else:
                for path in sorted(point["paths"], key=lambda value: value["through"], reverse=True):
                    receipt_hash = path["receipt"]
                    proof_hash = plan["evidence"].get(f"proof:{key}:{receipt_hash}")
                    if proof_hash in proofs:
                        expected = proofs[proof_hash]
                        break
                else:
                    raise RecoveryError(f"V52_MAINTENANCE_V2_PROOF_REQUIRED:{key}")
            checks[key] = (point["head"], archives[receipt_hash], expected)
        return checks

    def _verify_retained(self, checks, lease, run_id):
        checks_done = {}
        for key, (checkpoint, receipt, expected) in sorted(checks.items()):
            # The restored baseline is consumed in place. Extra space covers
            # SQLite replay, its journal and the verified native session cache.
            replay = 96 * MIB
            lease.check(additional=receipt["baseline_bytes"] + receipt["journal_bytes"] + replay + IN_FLIGHT)
            root = safe_path(self.epoch.scratch / f"mrestore-{run_id[:8]}-{digest(key)[:12]}", file=False)
            root.mkdir()
            workspace = Epoch(self.epoch.scratch, root)
            target = root / "restore-maintenance.sqlite3"
            result = restore_archived(workspace, self.backend, receipt, target,
                                      sequence=checkpoint["sequence"], fingerprint_v2=True,
                                      max_target_bytes=receipt["baseline_bytes"] + replay,
                                      capacity_probe=lambda: lease.check(additional=IN_FLIGHT),
                                      failpoint=lambda _: lease.check(additional=IN_FLIGHT))
            if result["head"] != checkpoint or result["fingerprints"] != expected:
                raise RecoveryError("V52_MAINTENANCE_RESTORED_FINGERPRINT_MISMATCH")
            proof = root / f"restore-proof-{checkpoint['sequence']}.json"
            proof_hash = validate_seal(read_json(safe_path(proof)), RESTORED)["document_sha256"]
            require_file(target, result["output_sha256"])
            write_immutable(root / "verified.json", seal({"contract": "STORAGE_V52_MAINTENANCE_RESTORE_V1",
                            "point_id": key, "proof_sha256": proof_hash, "output_sha256": result["output_sha256"]}))
            target.unlink()
            checks_done[key] = proof_hash
        return checks_done