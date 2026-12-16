import csv
import importlib.util
from pathlib import Path
import sqlite3
from contextlib import contextmanager

import pytest


def test_inventory_finds_sqlite_by_header_without_extension(tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts" / "inventory_historical_action_backups.py"
    spec = importlib.util.spec_from_file_location("historical_inventory_test", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    scan = tmp_path / "scan"
    scan.mkdir()
    content = scan / "deep"
    content.mkdir()
    raw = content / "no-extension"
    with sqlite3.connect(raw) as db:
        db.execute("CREATE TABLE SKU(id INTEGER)")
    (content / "kopia.repository").write_text("metadata", encoding="utf-8")
    (content / "fake.sqlite3").write_bytes(b"not SQLite" * 100)
    output = tmp_path / "reports"
    counts = module.candidates(scan, output)
    assert counts["unreadable"] == 0
    with (output / "signatures.csv").open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert {(Path(row["path"]).name, row["kind"]) for row in rows} == {
        ("no-extension", "SQLITE_SIGNATURE"),
        ("kopia.repository", "KOPIA_METADATA_CANDIDATE"),
    }


def test_inventory_resume_rewinds_uncheckpointed_rows(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import inventory_historical_action_backups as inventory

    volume = tmp_path / "volume"
    volume.mkdir()
    synthetic = inventory.SQLITE_HEADER + bytes(512)
    for name in ("备份一", "备份二"):
        (volume / name).write_bytes(synthetic)
    reports = tmp_path / "reports"
    actual_scandir = inventory.os.scandir

    def interrupt(entries):
        yield next(entries)
        raise KeyboardInterrupt

    @contextmanager
    def interrupted_scan(path):
        with actual_scandir(path) as entries:
            yield interrupt(entries) if path == volume else entries

    with monkeypatch.context() as patch:
        patch.setattr(inventory.os, "scandir", interrupted_scan)
        with pytest.raises(KeyboardInterrupt):
            inventory.candidates(volume, reports)
    table = reports / "signatures.csv"
    assert len(table.read_text(encoding="utf-8-sig").splitlines()) == 2
    counts = inventory.candidates(volume, reports, resume=True)
    assert counts["signatures"] == 2
    with table.open(encoding="utf-8-sig", newline="") as stream:
        assert {Path(row["path"]).name for row in csv.DictReader(stream)} == {"备份一", "备份二"}
    completed = table.read_bytes()
    assert inventory.candidates(volume, reports, resume=True) == counts
    assert table.read_bytes() == completed


def test_enrichment_recognizes_active_reference_and_refreshes_missing_file_id(tmp_path, monkeypatch):
    import json
    import shutil

    from action_tracker.database.connection import connect
    from action_tracker.database.production import CommitBundle, ProductionWriter

    scripts = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    from enrich_historical_action_backups import enrich
    from inventory_historical_action_backups import candidates

    volume = tmp_path / "volume"
    volume.mkdir()
    primary = volume / "primary.sqlite3"
    commit = ProductionWriter(primary, role="PRIMARY").commit(
        CommitBundle(run_id="inventory-seed", observation_date="2026-12-08", qa_state="PASS")
    )
    with connect(primary) as db:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    backup = volume / "backup_without_extension"
    shutil.copyfile(primary, backup)
    marker = tmp_path / "active.json"
    marker.write_text(json.dumps({"rollback": {"backup": str(backup)}}), encoding="utf-8")
    reports = tmp_path / "reports"
    candidates(volume, reports)
    scan = reports / "signatures.csv"
    with scan.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    with scan.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        for row in rows:
            writer.writerow({**row, "volume_device": 0, "file_id": 0, "links": 0})
    output = reports / "enriched.csv"
    result = enrich(scan, output, primary=primary, deployment=marker)
    assert result["classifications"] == {
        "PROTECTED_CURRENT_PRIMARY": 1, "PROTECTED_DEPLOYMENT_REFERENCE": 1,
    }
    with output.open(encoding="utf-8-sig", newline="") as stream:
        row = next(item for item in csv.DictReader(stream) if item["classification"] == "PROTECTED_DEPLOYMENT_REFERENCE")
    assert row["commit_id"] == commit
    assert int(row["file_id"]) == backup.stat().st_ino
    assert row["disposition"] == "KEEP_PENDING_CLEARANCE"


def test_enrichment_inspects_archive_members_regardless_of_extension(tmp_path, monkeypatch):
    import gzip
    import hashlib
    import zipfile

    scripts = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    from enrich_historical_action_backups import enrich
    from inventory_historical_action_backups import candidates

    volume = tmp_path / "volume"
    volume.mkdir()
    primary = volume / "primary"
    with sqlite3.connect(primary) as db:
        db.execute("CREATE TABLE SKU(id INTEGER)")
    with zipfile.ZipFile(volume / "research.xlsx", "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("xl/media/image01.jpg", primary.read_bytes())
        archive.writestr("xl/worksheets/sheet1.xml", "<sheet/>" * 100)
    assert (volume / "research.xlsx").stat().st_size < 512
    deployment = tmp_path / "active.json"
    deployment.write_text("{}", encoding="utf-8")
    reports = tmp_path / "reports"
    candidates(volume, reports, small_archives_only=True)
    result = reports / "enriched.csv"
    enrich(reports / "signatures.csv", result, primary=primary, deployment=deployment)
    with result.open(encoding="utf-8-sig", newline="") as stream:
        archive_row = next(row for row in csv.DictReader(stream)
                           if row["classification"] == "SQLITE_ARCHIVE_MEMBER")
    assert archive_row["member"] == "xl/media/image01.jpg"
    assert archive_row["disposition"] == "KEEP_PENDING_CLEARANCE"
    assert archive_row["member_sha256"] == hashlib.sha256(primary.read_bytes()).hexdigest()

    (volume / "snapshot").write_bytes(gzip.compress(primary.read_bytes()))
    (volume / "page").write_bytes(gzip.compress(b"<!DOCTYPE html><html>Source evidence</html>"))
    with zipfile.ZipFile(volume / "outer", "w") as archive:
        archive.writestr("another.xml", (volume / "research.xlsx").read_bytes())
    archive_reports = tmp_path / "archive-reports"
    candidates(volume, archive_reports)
    archive_result = archive_reports / "enriched.csv"
    enrich(archive_reports / "signatures.csv", archive_result, primary=primary, deployment=deployment)
    with archive_result.open(encoding="utf-8-sig", newline="") as stream:
        by_kind = {row["classification"]: row for row in csv.DictReader(stream)}
    assert by_kind["SQLITE_GZIP_PAYLOAD"]["member_sha256"] == archive_row["member_sha256"]
    assert by_kind["GZIP_TEXT_PAYLOAD_PREFIX"]["disposition"] == "KEEP_PENDING_CLEARANCE"
    assert by_kind["NESTED_ARCHIVE_UNRESOLVED"]["member"] == "another.xml"


def test_kopia_probe_separates_repository_roots_from_session_cache(tmp_path, monkeypatch):
    import hashlib
    import json

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from inventory_kopia_roots import classify

    root = tmp_path / "volume"
    repository = root / "repo"
    repository.mkdir(parents=True)
    marker = repository / "kopia.repository.f"
    marker.write_text("local repository descriptor", encoding="utf-8")
    (repository / "pack.f").write_bytes(b"x" * 4096)
    configs = []
    for alias in ("first", "second"):
        session = root / alias
        cache = session / "cache"
        cache.mkdir(parents=True)
        (cache / "kopia.repository").write_text("cache copy", encoding="utf-8")
        config = session / "repository.config"
        config.write_text(json.dumps({
            "storage": {"type": "filesystem", "config": {"path": str(repository)}},
            "password": "must-not-appear-in-inventory",
        }), encoding="utf-8")
        configs.extend([config, cache / "kopia.repository"])
    files = []
    rows = classify([marker, *configs], root, file_rows=files, hash_files=True)
    repositories = [item for item in rows if item["classification"] == "KOPIA_FILESYSTEM_REPOSITORY"]
    assert len(repositories) == 1
    assert repositories[0]["config_count"] == 2
    assert repositories[0]["files"] == 2
    assert sum(row["classification"] == "SESSION_CACHE_MARKER" for row in rows) == 2
    assert "must-not-appear-in-inventory" not in json.dumps(rows)
    assert {Path(row["path"]).name for row in files} == {"kopia.repository.f", "pack.f"}
    pack = next(row for row in files if Path(row["path"]).name == "pack.f")
    assert pack["sha256"] == hashlib.sha256(b"x" * 4096).hexdigest()
    assert pack["status"] == "RETAIN_PENDING_CLEARANCE"
