"""Offline sizing and migration rehearsal. Input is a verified isolated file run."""
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo
import csv
import json
import os
import sqlite3
import sys
import zipfile

from action_tracker.config import load_settings
from action_tracker.excel.reader import load_long_term_official, read_event_history, read_price_history
from action_tracker.localization.release_gate import PROVENANCE_FIELDS, APPROVED_REVIEW_STATUSES
from action_tracker.operations.file_delta import base_dir, master_source
from action_tracker.operations.file_pipeline import _json, read_current, _root, _digest
from action_tracker.operations.file_services import current_source
from action_tracker.services.hashing import localization_field_source_hashes
from action_tracker.services.normalization import fmt_date

ES = "name_es cat1_es cat2_es spec_es desc_es details_es product_url image_url".split()
MADRID = ZoneInfo("Europe/Madrid")


def cents(value):
    if value in (None, ""):
        return None
    amount = Decimal(str(value)) * 100
    if amount != amount.to_integral_value():
        raise ValueError(f"SUB_CENT:{value}")
    return int(amount)


def approval(row, key, field, source):
    meta = row.get("zh_field_provenance", {}).get(field, {})
    actor, stamp = meta.get("approved_by"), meta.get("approved_at")
    if not row.get(key):
        return "PENDING", "EMPTY", None, None
    if not meta or meta.get("source_hash") != source or meta["value"] != row[key]:
        return "REVIEW", "NO_MATCHING_PROOF", None, None
    if meta.get("freshness_status") != "CURRENT":
        return "STALE", "STALE", actor, stamp
    if meta.get("review_status") not in APPROVED_REVIEW_STATUSES:
        return "REVIEW", "NOT_APPROVED", actor, stamp
    if not actor or not stamp:
        return "REVIEW", "MISSING_APPROVAL_METADATA", actor, stamp
    try:
        if datetime.fromisoformat(stamp).utcoffset() is None:
            raise ValueError
    except ValueError:
        return "REVIEW", "INVALID_APPROVAL_TIME", actor, None
    return "APPROVED", None, actor, stamp


def product(sku, row):
    return (sku, *(row.get(k) or None for k in ES), None, row.get("unit_price"),
            cents(row.get("current_price")), cents(row.get("original_price")), row.get("discount"),
            row.get("promotion"), row.get("is_new_badge"), row.get("sustainable"), row.get("raw_tags"),
            json.dumps(localization_field_source_hashes({k: row.get(k) for k in ES}), separators=(",", ":")))


def history(rows, price):
    positions = Counter()
    for r in rows:
        sku, day = str(r["SKU"]), fmt_date(r["日期"])
        positions[sku, day] += 1
        if price:
            data = (r["变化类型"], cents(r["旧售价 (€)"]), cents(r["新售价 (€)"]), cents(r["原价 (€)"]))
        else:
            data = (r["事件类型"], r["旧值"], r["新值"], r["备注"])
        yield (sku, day, positions[sku, day], *data)


def verify(db):
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("INVALID_DATABASE")
    counts = {k: db.execute("SELECT count(*) FROM " + k).fetchone()[0]
              for k in ("runs","products","sku_state","price_events","events","translations","current_es","current_zh")}
    counts["approved"] = db.execute("SELECT count(*) FROM translations WHERE status='APPROVED'").fetchone()[0]
    return counts


def snapshot(db, output, day):
    """One compressed database + two recovery CSVs. No deletions."""
    import shutil
    import tempfile
    size = db.execute("PRAGMA page_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0]
    if shutil.disk_usage(output).free < size * 4 + 512 * 1024**2:
        raise OSError("BACKUP_SKIPPED_LOW_SPACE")
    dest = output / (day + ".zip")
    if dest.exists():
        raise FileExistsError(dest)
    with tempfile.TemporaryDirectory(dir=output) as name:
        folder = Path(name)
        backup = folder / "action.sqlite"
        copy = sqlite3.connect(backup)
        try:
            db.backup(copy)
            counts = verify(copy)
            for label, query in (("approved","SELECT * FROM translations WHERE status='APPROVED'"),
                                 ("prices","SELECT * FROM price_events")):
                with (folder / (label+".csv")).open("w", encoding="utf-8-sig", newline="") as f:
                    cur = copy.execute(query)
                    writer = csv.writer(f)
                    writer.writerow([x[0] for x in cur.description])
                    writer.writerows(cur)
        finally:
            copy.close()
        bundle = folder / "bundle.zip"
        with zipfile.ZipFile(bundle,"x",zipfile.ZIP_DEFLATED) as z:
            for item in (backup,folder/"approved.csv",folder/"prices.csv"):
                z.write(item, item.name)
        with zipfile.ZipFile(bundle) as z:
            if z.testzip():
                raise ValueError("CORRUPT_BACKUP")
            restore = Path(z.extract("action.sqlite", folder/"restored"))
            if _digest(restore) != _digest(backup):
                raise ValueError("RESTORE_HASH")
            compressed = z.getinfo("action.sqlite").compress_size
        check = sqlite3.connect(restore.as_uri()+"?mode=ro",uri=True)
        try:
            if verify(check) != counts:
                raise ValueError("RESTORE_COUNTS")
        finally:
            check.close()
        os.link(bundle, dest)
    return {"archive_bytes":dest.stat().st_size, "compressed_db_bytes":compressed, "restored":counts}


def migrate(cfg, output):
    root = _root(cfg)
    gen, snap, proof = read_current(cfg)
    source = current_source(cfg)
    if gen.name != source.source_commit_id:
        raise ValueError("SOURCE_CHANGED")
    target = output.resolve()
    if not target.is_relative_to(root.parent.parent / "verification") or target != output:
        raise ValueError("ISOLATED_OUTPUT_ONLY")
    target.mkdir(parents=True,exist_ok=True)
    run = source.run_id
    stamp = datetime.fromisoformat(_json(snap/"run_report.json")["finished_at"])
    day = source.export_date
    if stamp.utcoffset() is None or stamp.astimezone(MADRID).date().isoformat() != day:
        raise ValueError("INVALID_BUSINESS_DAY")
    evidence = _digest(gen/"commit.json")
    path = target/"action.sqlite"
    if path.exists():
        existing = sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)
        try:
            if existing.execute("SELECT run_id,evidence FROM runs").fetchall() != [(run, evidence)]:
                raise ValueError("TARGET_NOT_EMPTY")
            return {"state":"ALREADY_IMPORTED","counts":verify(existing)}
        finally:
            existing.close()
    project = root.parent.parent
    with zipfile.ZipFile(target/"before.zip", "x", zipfile.ZIP_DEFLATED) as z:
        for directory in (root/"generations", snap, project/"config", project/"data/dictionary", project/"runtime/dictionary"):
            for item in directory.rglob("*"):
                if item.is_file() and item.resolve()==item and item.suffix.lower() in {".csv",".xlsx",".xml",".json",".jsonl",".delta"}:
                    z.write(item, item.relative_to(project))
    with zipfile.ZipFile(target/"before.zip") as z:
        if z.testzip():
            raise ValueError("INPUT_BACKUP_FAILED")
    master = master_source(gen,proof)
    current = {str(r["sku"]):r for r in source.records}
    known_path = base_dir(gen,proof)/"state/known_skus.csv"
    with known_path.open(encoding="utf-8-sig") as f:
        states = {r["official_sku"]:r for r in csv.DictReader(f)}
    catalog = load_long_term_official(master)
    prices = list(history(read_price_history(master),True))
    events = list(history(read_event_history(master),False))
    skus = set(states)|set(current)|set(catalog)|{r[0] for r in prices+events}
    if len(current)!=len(source.records) or read_current(cfg)[2]!=proof:
        raise ValueError("SOURCE_CHANGED_OR_DUPLICATE")
    rows, lifecycle, translations, expected, issues = [], [], [], {}, Counter()
    for sku in sorted(skus):
        row = current.get(sku,catalog.get(sku,{}))
        state = states.get(sku,{})
        rows.append(product(sku,row))
        status = state.get("last_status") or ("HISTORICAL" if sku in catalog else "UNKNOWN")
        if (status=="ACTIVE") != (sku in current):
            issues["active_vs_membership"]+=1
        if row.get("original_price") is not None and row.get("current_price") and row["original_price"]<=row["current_price"]:
            issues["original_price"]+=1
        lifecycle.append((sku,status,state.get("first_seen_date") or row.get("first_seen"),state.get("last_seen_date") or row.get("last_seen"),
                          state.get("missing_count") or None,state.get("last_missing_date") or None,state.get("offline_date") or None,
                          state.get("last_state_observation_date") or None,run if sku in current else None))
        hashes = json.loads(rows[-1][-1])
        values=[]
        for key,field in PROVENANCE_FIELDS.items():
            if sku not in current and not row.get(key):
                continue
            status,reason,by,at = approval(row,key,field,hashes[field])
            translations.append((sku,field,hashes[field],row.get(key) or None,status,by,at,reason))
            if reason and sku in current:
                issues[reason]+=1
            values.append(row[key] if status=="APPROVED" else None)
        if sku in current:
            expected[sku]=tuple(values)
    db = sqlite3.connect(path)
    try:
        db.executescript(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8-sig"))
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?)",(run,day,stamp.astimezone(timezone.utc).isoformat(),1,len(current),evidence,json.dumps(issues)))
            for name,items in (("products",rows),("sku_state",lifecycle),("price_events",prices),("events",events),("translations",translations)):
                if items:
                    cols = "(official_sku," + ",".join(ES) + ",image_path,unit_price,current_cents,original_cents,discount,promotion,is_new_badge,sustainable,raw_tags,source_hashes)" if name=="products" else ""
                    db.executemany("INSERT INTO "+name+cols+" VALUES ("+",".join("?" for _ in items[0])+")",items)
            counts = verify(db)
            if counts["products"]!=len(skus) or counts["price_events"]!=len(prices) or counts["events"]!=len(events):
                raise ValueError("COUNT_MISMATCH")
            if {r[0]:r[1:] for r in db.execute("SELECT * FROM current_zh")} != expected:
                raise ValueError("ZH_PARITY")
            if {r[0]:r[:-2] for r in db.execute("SELECT * FROM current_es")} != {k:product(k,v) for k,v in current.items()}:
                raise ValueError("ES_PARITY")
            if counts["approved"]!=sum(bool(x) for row in expected.values() for x in row):
                raise ValueError("APPROVAL_COUNT")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        backup = snapshot(db,target,day)
        return {"counts":counts,"known":len(states),"catalog":len(catalog),"warnings":issues,"db_bytes":path.stat().st_size,
                "archive":backup,"historical_only":len(skus-set(states)),"source_before_bytes":(target/"before.zip").stat().st_size,
                "approval_status":dict(db.execute("SELECT status,count(*) FROM translations GROUP BY status")),
                "duplicate_first_seen":db.execute("SELECT count(*) FROM (SELECT official_sku FROM events WHERE kind='FIRST_SEEN' GROUP BY 1 HAVING count(*)>1)").fetchone()[0]}
    finally:
        db.close()


if __name__ == "__main__":
    config=load_settings(overlay_paths=[os.environ["ACTION_TRACKER_CONFIG_PROFILE"]])
    print(json.dumps(migrate(config,Path(sys.argv[1])),ensure_ascii=False,indent=2))
