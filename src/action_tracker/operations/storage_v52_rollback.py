"""Build a legacy-compatible database from a verified latest V5.2 restore."""
from contextlib import closing
from pathlib import Path
import sqlite3
from time import monotonic

from .backup_sets import read_json, safe_path, seal, validate_seal, write_immutable
from .storage_foundation import read_database, sha256_file
from .storage_lifecycle import require_candidate
from .storage_v5_archive import RESTORED
from .storage_v5_changes import HEAD_TABLE, schema_hash, sha
from .storage_v5_epoch import RecoveryError, business_head, epoch_lock, head
from .storage_v52_fingerprint import CONTRACT as FINGERPRINT_V2, persistent_table_fingerprints


CONTRACT = "ACTION_V52_ISOLATED_LEGACY_ROLLBACK_V1"
OVERHEAD = 32 * 1024**2


def rehearse_legacy_rollback(epoch, restored: Path, proof_file: Path, target: Path, legacy_schema: str):
    """The live candidate is a read-only HEAD witness. The result is a new file."""
    scope = require_candidate(epoch.scratch)
    source = safe_path(restored)
    proof = safe_path(proof_file)
    output = safe_path(target, file=False)
    if (not source.is_relative_to(scope) or source.is_relative_to(epoch.root)
            or source == epoch.database or proof.parent != source.parent
            or output.parent.parent != scope or not output.parent.is_dir()
            or output.parent in {epoch.root, source.parent}
            or not output.name.startswith("rollback-") or output.suffix != ".sqlite3"):
        raise RecoveryError("V52_ROLLBACK_REQUIRES_SEPARATE_OWNED_WORKSPACES")
    if output.exists() or output.with_suffix(".receipt.json").exists():
        raise RecoveryError("V52_ROLLBACK_OUTPUT_EXISTS")
    if epoch.budget is None:
        raise RecoveryError("V52_ROLLBACK_CAPACITY_ADMISSION_REQUIRED")
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = source.with_name(source.name + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            raise RecoveryError("V52_ROLLBACK_RESTORED_SOURCE_HAS_SIDECAR")

    witness = validate_seal(read_json(proof), RESTORED)
    result = witness["restored"]
    bits = result.get("fingerprints", {})
    if (result["status"] != "PASS" or result.get("integrity") != "PASS"
            or result.get("foreign_keys") != "PASS"
            or bits.get("fingerprint_contract_version") != FINGERPRINT_V2
            or not result.get("output_sha256")):
        raise RecoveryError("V52_ROLLBACK_RESTORE_PROOF_MISMATCH")
    prior_tables = dict(bits["tables"])
    if prior_tables.pop(HEAD_TABLE, {}).get("row_count") != 1:
        raise RecoveryError("V52_ROLLBACK_CONTROL_HEAD_MISSING")
    size = source.stat().st_size
    with epoch.budget.admit(peak=size + OVERHEAD, final=size + OVERHEAD) as lease, epoch_lock(epoch.lock):
        with read_database(epoch.database) as current:
            tip = head(current)
        if not tip or not tip["business_commit"] or tip != result["head"]:
            raise RecoveryError("V52_ROLLBACK_PROOF_IS_NOT_LATEST_HEAD")
        if sha256_file(source) != result["output_sha256"]:
            raise RecoveryError("V52_ROLLBACK_RESTORED_SOURCE_HASH_MISMATCH")
        last_probe = 0.0

        def monitor_copy(*_):
            nonlocal last_probe
            now = monotonic()
            if now - last_probe >= 0.25:
                lease.check()
                last_probe = now

        with read_database(source, immutable=True) as saved:
            if head(saved) != tip or schema_hash(saved) != tip["schema_hash"]:
                raise RecoveryError("V52_ROLLBACK_RESTORED_HEAD_MISMATCH")
            with output.open("xb"):
                pass
            with closing(sqlite3.connect(output)) as target_db:
                saved.backup(target_db, pages=1024, progress=monitor_copy)
                lease.check()
                target_db.execute("PRAGMA foreign_keys=ON")
                target_db.execute("BEGIN IMMEDIATE")
                target_db.execute(f"DROP TABLE main.{HEAD_TABLE}")
                lease.check()
                if schema_hash(target_db) != legacy_schema:
                    raise RecoveryError("V52_ROLLBACK_LEGACY_SCHEMA_MISMATCH")
                if business_head(target_db) != tip["business_commit"]:
                    raise RecoveryError("V52_ROLLBACK_DISCARDED_BUSINESS_HEAD")
                if persistent_table_fingerprints(target_db) != prior_tables:
                    raise RecoveryError("V52_ROLLBACK_BUSINESS_FINGERPRINTS_CHANGED")
                if ([row[0] for row in target_db.execute("PRAGMA integrity_check")] != ["ok"]
                        or list(target_db.execute("PRAGMA foreign_key_check"))):
                    raise RecoveryError("V52_ROLLBACK_SQLITE_CHECK_FAILED")
                target_db.commit()
        receipt = seal({
            "contract": CONTRACT, "status": "PASS", "latest_head": tip,
            "restore_proof_sha256": witness["document_sha256"],
            "legacy_schema_sha256": legacy_schema, "legacy_output_sha256": sha256_file(output),
            "legacy_output_bytes": output.stat().st_size, "persistent_tables_sha256": sha(prior_tables),
            "verified_tables": sum(table["included"] for table in prior_tables.values()),
            "integrity": "PASS", "foreign_keys": "PASS",
        })
        write_immutable(output.with_suffix(".receipt.json"), receipt)
    return receipt
