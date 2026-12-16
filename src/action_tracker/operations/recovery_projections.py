"""Rebuild isolated compatibility projections from a recovered SQLite commit."""
from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from pathlib import Path

import openpyxl
from openpyxl.cell import WriteOnlyCell

from .. import state
from ..database.repository import ProductionRepository
from ..excel.reader import ES_MAP, ZH_MAP
from ..excel.writer import EVENT_HISTORY_HEADERS, PRICE_HISTORY_HEADERS, RUN_LOG_HEADERS, _cell
from ..services.review import REVIEW_HEADERS
from .backup_manager import _publish_json, _sync_directory
from .storage_foundation import StorageError, database_identity, read_database, sha256_file

log = logging.getLogger(__name__)


def _publish_projection_directory(staging: Path, final: Path) -> None:
    """Retry brief Windows directory sharing/permission failures, fail closed otherwise."""
    delays = (0.05, 0.15, 0.35, 0.75, 1.5)
    for attempt in range(len(delays) + 1):
        if final.exists() or final.is_symlink():
            raise StorageError('RECOVERY_PROJECTION_TARGET_EXISTS')
        try:
            os.rename(staging, final)
            return
        except OSError as exc:
            if getattr(exc, 'winerror', None) not in (5, 32, 33) or attempt == len(delays):
                raise
            log.warning('Recovery projection directory rename blocked (winerror=%s, attempt=%s): %s',
                        exc.winerror, attempt + 1, exc)
            time.sleep(delays[attempt])


def _sheet(workbook, title, headers, rows) -> int:
    ws = workbook.create_sheet(title)
    ws.append(list(headers))
    count = 0
    for row in rows:
        values = []
        for value in row:
            cell = WriteOnlyCell(ws, value=_cell(value))
            if cell.data_type in {"f", "e"}:
                cell.data_type = "s"
            values.append(cell)
        ws.append(values)
        count += 1
    return count


def _prices(db):
    for row in db.execute("SELECT canonical_id,official_sku,observed_at,old_price,new_price,change_type "
                          "FROM price_history ORDER BY observed_at,id"):
        canonical, sku, day, before, after, change = row
        amount = after - before if before is not None else None
        percent = amount / before * 100 if amount is not None and before else None
        yield canonical, sku, day, before, after, None, change, amount, percent, None, None, None


def _events(db):
    for row in db.execute("SELECT canonical_id,official_sku,occurred_at,event_type,old_value,new_value,evidence "
                          "FROM event_history ORDER BY occurred_at,id"):
        yield (*row[:6], None, row[6])


def _runs(db):
    rows = db.execute("SELECT r.run_id,r.run_date,r.status,r.qa_state,r.started_at,r.ended_at,e.evidence_json "
                      "FROM runs r LEFT JOIN run_evidence e USING(run_id) ORDER BY r.run_date,r.run_id")
    for run_id, day, status, qa, started, ended, evidence in rows:
        details = json.loads(evidence or "{}")
        stored = details.get("run_log") if isinstance(details, dict) else None
        row = dict(stored) if isinstance(stored, dict) else {}
        row.update({"Run ID": run_id, "运行日期": day, "QA状态": qa, "运行状态": status,
                    "开始时间": row.get("开始时间") or started, "结束时间": row.get("结束时间") or ended})
        yield (row.get(column) for column in RUN_LOG_HEADERS)


def _reviews(db):
    for row in db.execute("SELECT created_at,entity_id,issue_type,evidence,decision_value,suggested_action,decision "
                          "FROM reviews WHERE status='PENDING' ORDER BY created_at,review_id"):
        yield (*row[:5], None, *row[5:])


def _render_master(database: Path, master: Path, records: list[dict], head: str) -> dict:
    workbook = openpyxl.Workbook(write_only=True)
    try:
        counts = {}
        for title, mapping in (("01_SKU_ZH_CURRENT", ZH_MAP), ("02_SKU_ES_CURRENT", ES_MAP)):
            counts[title] = _sheet(workbook, title, mapping,
                                   ((record.get(key) for key in mapping.values()) for record in records))
        with read_database(database) as db:
            db.execute("BEGIN")
            if database_identity(db)["commit_id"] != head:
                raise StorageError("RECOVERY_PROJECTION_HEAD_CHANGED")
            for name, headers, rows in (
                ("03_PRICE_HISTORY", PRICE_HISTORY_HEADERS, _prices(db)),
                ("04_EVENT_HISTORY", EVENT_HISTORY_HEADERS, _events(db)),
                ("05_RUN_LOG", RUN_LOG_HEADERS, _runs(db)),
                ("06_REVIEW_QUEUE", REVIEW_HEADERS, _reviews(db)),
            ):
                counts[name] = _sheet(workbook, name, headers, rows)
        workbook.save(master)
    finally:
        workbook.close()

    verified = openpyxl.load_workbook(master, read_only=True, data_only=False)
    try:
        if set(verified.sheetnames) != set(counts):
            raise StorageError("RECOVERY_MASTER_SHEETS_MISMATCH")
        expected_skus = [str(record["sku"]) for record in records]
        for name in ("01_SKU_ZH_CURRENT", "02_SKU_ES_CURRENT"):
            rows = verified[name].iter_rows(values_only=True)
            header = next(rows)
            sku_index = header.index("SKU")
            if [str(row[sku_index]) for row in rows] != expected_skus:
                raise StorageError("RECOVERY_MASTER_SKU_ORDER_MISMATCH")
        for name in ("03_PRICE_HISTORY", "04_EVENT_HISTORY", "05_RUN_LOG", "06_REVIEW_QUEUE"):
            if sum(1 for _ in verified[name].iter_rows(values_only=True)) - 1 != counts[name]:
                raise StorageError("RECOVERY_MASTER_HISTORY_COUNT_MISMATCH")
    finally:
        verified.close()
    return counts


def rebuild_recovery_projections(database: Path, head: str) -> dict:
    """Create canonical outputs beside the isolated candidate. Never use a live workbook."""
    repository = ProductionRepository(database)
    if repository.current_head() != head:
        raise StorageError("RECOVERY_PROJECTION_HEAD_CHANGED")
    records = repository.load_current_export_records()
    known = repository.load_known_skus()
    offline = repository.load_offline_skus()
    stem = database.stem + ".projections"
    final = database.parent / stem
    if final.exists() or final.is_symlink():
        raise StorageError("RECOVERY_PROJECTION_TARGET_EXISTS")
    with tempfile.TemporaryDirectory(prefix=".projection-", dir=database.parent) as work:
        staging = Path(work) / stem
        staging.mkdir()
        master = staging / "Action_Master.xlsx"
        sheets = _render_master(database, master, records, head)
        for writer, rows in ((state.stage_known_skus, known), (state.stage_offline_skus, offline)):
            temporary, target = writer(staging, rows)
            state.commit_state_file(temporary, target)
        if repository.current_head() != head:
            raise StorageError("RECOVERY_PROJECTION_HEAD_CHANGED")
        hashes = {name: sha256_file(staging / name) for name in
                  ("Action_Master.xlsx", "known_skus.csv", "offline_skus.csv")}
        report = {"status": "ISOLATED_PROJECTIONS_VERIFIED", "commit_id": head,
                  "output_dir": str(final), "sheets": sheets, "known_count": len(known),
                  "offline_count": len(offline), "sha256": hashes}
        _publish_json(staging / "projection-receipt.json", report)
        _publish_projection_directory(staging, final)
        _sync_directory(final.parent)
        return report
