"""Read-only enrichment of Action historical backup inventory candidates."""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
import sqlite3
import zipfile
from pathlib import Path

from action_tracker.database.storage_ledger import schema_fingerprint
from action_tracker.operations.storage_foundation import database_identity, read_database, sha256_file
from benchmark_sqlite_backup_v1 import allocated_bytes
from inventory_historical_action_backups import SQLITE_HEADER


_COLUMNS = (
    "path", "kind", "member", "size_bytes", "allocated_bytes", "file_id", "links",
    "created_at_ns", "modified_at_ns", "sha256", "schema_hash", "database_id",
    "database_role", "commit_id", "source_database", "production_reference",
    "classification", "disposition", "member_sha256", "member_size_bytes", "detail",
)
_ZIP_BUFFER_LIMIT = 32 * 1024**2


def _ident(path: Path, row: dict) -> bool:
    stat = path.stat()
    keys = ("file_id", "links", "volume_device")
    identifiers = (stat.st_ino, stat.st_nlink, stat.st_dev)
    return (stat.st_size == int(row["size_bytes"]) and stat.st_mtime_ns == int(row["modified_at_ns"])
            and all(int(row[key]) in (0, value) for key, value in zip(keys, identifiers)))


def _reference_paths(document, path=""):
    if isinstance(document, dict):
        for key, value in document.items():
            yield from _reference_paths(value, f"{path}.{key}" if path else key)
    elif isinstance(document, list):
        for index, value in enumerate(document):
            yield from _reference_paths(value, f"{path}[{index}]")
    elif isinstance(document, str) and Path(document).is_absolute():
        yield Path(document).resolve(), path


def _archive_rows(path: Path, row: dict) -> list[dict]:
    with path.open("rb") as stream:
        header = stream.read(16)
    found = []
    if header.startswith(b"PK"):
        # Read small Office archives sequentially on HDDs. Keep larger archives
        # file-backed and cap the buffer even if the file grows after inventory.
        archive_input = path
        if int(row["size_bytes"]) <= _ZIP_BUFFER_LIMIT:
            with path.open("rb") as stream:
                content = stream.read(_ZIP_BUFFER_LIMIT + 1)
            if len(content) <= _ZIP_BUFFER_LIMIT:
                archive_input = io.BytesIO(content)
        with zipfile.ZipFile(archive_input) as archive:
            for member in archive.infolist():
                if member.is_dir() or member.file_size < len(SQLITE_HEADER):
                    continue
                try:
                    with archive.open(member) as stream:
                        member_header = stream.read(16)
                        if member_header == SQLITE_HEADER and member.file_size >= 512:
                            digest = hashlib.sha256(member_header)
                            for chunk in iter(lambda: stream.read(256 * 1024), b""):
                                digest.update(chunk)
                            found.append({**row, "member": member.filename,
                                          "classification": "SQLITE_ARCHIVE_MEMBER",
                                          "member_sha256": digest.hexdigest(),
                                          "member_size_bytes": member.file_size})
                except (RuntimeError, NotImplementedError, OSError, zipfile.BadZipFile) as exc:
                    found.append({**row, "member": member.filename,
                                  "classification": "ARCHIVE_MEMBER_UNRESOLVED", "detail": str(exc)})
                    continue
                if member_header.startswith((b"PK\x03\x04", b"7z\xbc\xaf", b"Rar!", b"\x1f\x8b")):
                    found.append({**row, "member": member.filename,
                                  "classification": "NESTED_ARCHIVE_UNRESOLVED",
                                  "member_size_bytes": member.file_size})
        return found or [{**row, "classification": "ZIP_NO_SQLITE_SIGNATURE_FOUND"}]
    if header.startswith(b"\x1f\x8b"):
        with gzip.open(path, "rb") as stream:
            first = stream.read(512)
            if len(first) >= 512 and first.startswith(SQLITE_HEADER):
                digest = hashlib.sha256(first)
                size = len(first)
                for chunk in iter(lambda: stream.read(256 * 1024), b""):
                    digest.update(chunk)
                    size += len(chunk)
                return [{**row, "classification": "SQLITE_GZIP_PAYLOAD",
                         "member_sha256": digest.hexdigest(), "member_size_bytes": size}]
        content = first.removeprefix(b"\xef\xbb\xbf").lstrip().lower()
        if content.startswith((b"<!doctype html", b"<html", b"<?xml")):
            return [{**row, "classification": "GZIP_TEXT_PAYLOAD_PREFIX",
                     "detail": "Text prefix only. Retain source; no container-wide absence assertion."}]
        return [{**row, "classification": "OTHER_GZIP_PAYLOAD_UNRESOLVED"}]
    return [{**row, "classification": "ARCHIVE_FORMAT_REQUIRES_RESOLUTION"}]


def _sqlite_row(file: Path, row: dict, primary: Path, references: dict[Path, list[str]]) -> dict:
    if file == primary or file.samefile(primary):
        return {**row, "production_reference": "configured_primary", "classification": "PROTECTED_CURRENT_PRIMARY"}
    with file.open("rb") as handle:
        if handle.read(16) != SQLITE_HEADER:
            return {**row, "classification": "FILE_CHANGED_SINCE_SIGNATURE_SCAN"}
    wal = Path(str(file) + "-wal")
    if wal.exists() and wal.stat().st_size:
        return {**row, "classification": "SQLITE_WAL_PRESENT_UNRESOLVED"}
    with read_database(file, immutable=True) as db:
        family = db.execute("SELECT 1 FROM sqlite_schema WHERE name='schema_metadata' AND type='table'").fetchone()
        if family is None:
            names = {name for (name,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            kind = "POSSIBLE_LEGACY_ACTION_REQUIRES_REVIEW" if names & {"action_products", "known_skus", "product_localizations"} else "APPLICATION_DATABASE_UNRESOLVED"
            return {**row, "schema_hash": schema_fingerprint(db), "classification": kind}
        identity = database_identity(db)
        metadata = identity["metadata"]
        schema = schema_fingerprint(db)
    if metadata.get("schema_family") != "ACTION_SQLITE_DATA":
        return {**row, "classification": "OTHER_DATABASE_FAMILY", "schema_hash": schema}
    digest = sha256_file(file)
    if not _ident(file, row):
        return {**row, "classification": "FILE_CHANGED_DURING_HASH"}
    artifact = Path(str(file) + ".asset.json")
    prior_evidence = {}
    if artifact.is_file():
        prior_evidence = json.loads(artifact.read_text(encoding="utf-8"))
    verified = prior_evidence.get("sha256") == digest and prior_evidence.get("commit_id") == identity["commit_id"]
    ref = references.get(file, [])
    if ref:
        kind = "PROTECTED_DEPLOYMENT_REFERENCE"
    elif verified:
        kind = "VERIFIED_HISTORICAL_BACKUP_CANDIDATE"
    else:
        kind = "ACTION_DATABASE_PURPOSE_UNRESOLVED"
    return {**row, "database_id": metadata.get("database_id"), "database_role": metadata.get("database_role"),
            "schema_hash": schema, "commit_id": identity["commit_id"], "sha256": digest,
            "source_database": prior_evidence.get("source") if verified else None,
            "production_reference": "; ".join(ref), "classification": kind}


def enrich(signatures: Path, result: Path, *, primary: Path, deployment: Path,
           include_archives: bool = True) -> dict:
    primary = primary.resolve(strict=True)
    refs: dict[Path, list[str]] = {}
    raw = deployment.read_bytes()
    for path, key in _reference_paths(json.loads(raw)):
        refs.setdefault(path, []).append(f"{deployment.name}:{key}")
    result.parent.mkdir(parents=True, exist_ok=True)
    from collections import Counter
    counts = Counter()
    with signatures.open(encoding="utf-8-sig", newline="") as stream, result.open(
            "x", encoding="utf-8-sig", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for row in csv.DictReader(stream):
            if not row.get("path") or not row.get("volume_device"):
                continue
            if not include_archives and row["kind"] == "ARCHIVE_SIGNATURE_UNINSPECTED":
                continue
            path = Path(row["path"])
            try:
                if path.resolve(strict=True) != path or not _ident(path, row):
                    findings = [{**row, "classification": "FILE_CHANGED_SINCE_SIGNATURE_SCAN"}]
                else:
                    info = path.stat()
                    row.update(file_id=info.st_ino, links=info.st_nlink, volume_device=info.st_dev)
                    row["allocated_bytes"] = allocated_bytes(path)
                    if row["kind"] == "SQLITE_SIGNATURE":
                        findings = [_sqlite_row(path, row, primary, refs)]
                    elif row["kind"] == "ARCHIVE_SIGNATURE_UNINSPECTED":
                        findings = _archive_rows(path, row)
                        if not _ident(path, row):
                            findings = [{**row, "classification": "FILE_CHANGED_DURING_ARCHIVE_INSPECTION"}]
                    else:
                        findings = [{**row, "classification": "KOPIA_REPOSITORY_REQUIRES_OWNER_REVIEW"}]
            except (OSError, RuntimeError, ValueError, sqlite3.Error, EOFError, zipfile.BadZipFile) as exc:
                findings = [{**row, "classification": "INSPECTION_UNRESOLVED", "detail": str(exc)}]
            for finding in findings:
                counts[finding["classification"]] += 1
                writer.writerow({**finding, "disposition": "KEEP_PENDING_CLEARANCE"})
                output.flush()
    return {"classifications": dict(counts), "deployment_sha256": hashlib.sha256(raw).hexdigest(),
            "snapshot_scan_rows_only": True}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--signatures", type=Path, required=True)
    parser.add_argument("--result", type=Path, required=True)
    parser.add_argument("--primary", type=Path, required=True)
    parser.add_argument("--deployment", type=Path, required=True)
    parser.add_argument("--sqlite-first", action="store_true")
    args = parser.parse_args()
    result = enrich(args.signatures, args.result, primary=args.primary, deployment=args.deployment,
                    include_archives=not args.sqlite_first)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
