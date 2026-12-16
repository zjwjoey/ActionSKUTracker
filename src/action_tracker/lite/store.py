"""The database commit is the publication point. Sealed files are input evidence only."""
import csv
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .pilot import ES, MADRID, approval, history, product
from .review import transaction
from ..excel.reader import load_current, load_long_term_official, read_event_history, read_price_history
from ..operations.file_collection_quality import review_collection
from ..operations.file_delta import base_dir, master_source
from ..operations.file_pipeline import _digest, _json, _root, read_generation
from ..operations.file_release import bind_approved_translations
from ..localization.release_gate import PROVENANCE_FIELDS
from ..services.hashing import localization_field_source_hashes
from ..services.normalization import canonical_id

EXTRA = "last_price price_direction price_change change_amount change_percent last_change_date price_min price_max translation_status match_status".split()
FLAGS = ("promotion", "is_new_badge", "sustainable")
LATEST = "SELECT evidence FROM runs WHERE complete=1 ORDER BY finished_at DESC,run_id DESC LIMIT 1"


def enabled(cfg):
    return (cfg.get("file_pipeline") or {}).get("lite_database") is True


def database(cfg):
    if not enabled(cfg):
        raise ValueError("LITE_DISABLED")
    root = _root(cfg)
    path = root / "lite" / "action.sqlite"
    if path.resolve() != path or any(Path(str(path)+s).resolve()!=Path(str(path)+s) for s in ("-wal","-shm","-journal")):
        raise ValueError("LITE_PATH_ALIAS")
    return path


def _head(db):
    row = db.execute(LATEST).fetchone()
    if not row:
        raise ValueError("LITE_NO_COMMITTED_RUN")
    return json.loads(row[0])


@contextmanager
def reading(cfg, generation=None):
    with closing(sqlite3.connect(database(cfg).as_uri()+"?mode=ro",uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        if generation is not None and _head(db)["manifest_sha256"] != _digest(generation/"commit.json"):
            raise ValueError("LITE_HEAD_CHANGED")
        yield db


def head(cfg):
    if not database(cfg).exists():
        raise FileNotFoundError(database(cfg))
    with reading(cfg) as db:
        return _head(db)


def _init(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.executescript(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8-sig"))


def _sealed(cfg, pointer):
    gen, snap, proof = read_generation(cfg, pointer)
    run = proof["run_id"]
    report, qa = _json(snap/"run_report.json"), _json(snap/"qa_report.json")
    if (report.get("run_id") != run or report.get("run_date") != proof["date"]
            or report.get("dry_run") is not False or report.get("observation_complete") is not True
            or report.get("commit_status") != "FULL_COMMIT" or qa.get("passed") is not True
            or qa.get("state") != "PASS" or report.get("today_sku") != proof["sku_count"]):
        raise ValueError("LITE_SOURCE_QA_BLOCKED")
    prior = [r for r in proof.get("collection_history", ()) if r["run_id"] != run]
    quality, _ = review_collection(cfg, report, prior_metrics=prior)
    if quality.state not in {"COLLECTION_OK","COLLECTION_WARN"}:
        raise ValueError("LITE_COLLECTION_BLOCKED")
    stamp = datetime.fromisoformat(report["finished_at"])
    if stamp.utcoffset() is None or stamp.astimezone(MADRID).date().isoformat() != proof["date"]:
        raise ValueError("LITE_INVALID_BUSINESS_DAY")
    return gen, proof, stamp.astimezone(timezone.utc).isoformat()


def _bound(cfg, gen, proof, rows):
    return bind_approved_translations(cfg, tuple(rows),
        generation=gen if "localization_approvals.json" in proof["files"] else None)


def _states(gen, proof):
    with (base_dir(gen,proof)/"state/known_skus.csv").open(encoding="utf-8-sig") as stream:
        states = list(csv.DictReader(stream))
    result = {r["official_sku"]:r for r in states}
    if len(result) != len(states) or "" in result:
        raise ValueError("LITE_INVALID_STATE_KEYS")
    return result


def _state(sku, item, row, run):
    return (sku, item.get("last_status") or ("HISTORICAL" if row else "UNKNOWN"),
            item.get("first_seen_date") or row.get("first_seen"), item.get("last_seen_date") or row.get("last_seen"),
            item.get("missing_count") or None, item.get("last_missing_date") or None, item.get("offline_date") or None,
            item.get("last_state_observation_date") or None, run)


def _append(db, table, rows):
    # Ordinals preserve legitimate same-day changes. Existing keys may never be rewritten.
    old = {tuple(r[:3]):tuple(r[3:]) for r in db.execute("SELECT * FROM "+table)}
    inserts = []
    for row in rows:
        data = tuple(str(v) if v is not None and table=="events" else v for v in row[3:])
        if row[:3] in old:
            if old[row[:3]] != data:
                raise ValueError(f"LITE_HISTORY_CHANGED:{table}:{row[:3]}")
        else:
            inserts.append(row)
    db.executemany("INSERT INTO "+table+" VALUES (?,?,?,?,?,?,?)", inserts)
    return len(inserts)


def _translations(db, current, historical):
    fields = []
    for sku, row in current.items():
        hashes = localization_field_source_hashes({k:row.get(k) for k in ES})
        for key, field in PROVENANCE_FIELDS.items():
            status, reason, by, at = approval(row, key, field, hashes[field])
            fields.append((sku,field,hashes[field],row.get(key) or None,status,by,at,reason))
    for sku,row in historical.items():
        hashes = localization_field_source_hashes({k:row.get(k) for k in ES})
        for key, field in PROVENANCE_FIELDS.items():
            if row.get(key):
                fields.append((sku,field,hashes[field],row[key],"REVIEW",None,None,"HISTORICAL"))
    db.execute("""UPDATE translations AS t SET status='STALE',reason='SOURCE_CHANGED'
      WHERE status<>'STALE' AND EXISTS(SELECT 1 FROM products p WHERE t.official_sku=p.official_sku
      AND t.source_hash<>json_extract(p.source_hashes,'$.'||t.field))""")
    db.executemany("""INSERT INTO translations VALUES (?,?,?,?,?,?,?,?)
        ON CONFLICT(official_sku,field,source_hash) DO UPDATE SET zh=excluded.zh,status=excluded.status,
        approved_by=excluded.approved_by,approved_at=excluded.approved_at,reason=excluded.reason
        WHERE translations.status!='APPROVED' OR excluded.status='APPROVED'""",fields)


def publish(cfg, pointer, parent=None):
    gen, proof, stamp = _sealed(cfg, pointer)
    path = database(cfg)
    first = not path.exists()
    if first and parent is not None:
        raise ValueError("LITE_PARENT_MISSING")
    if not first and head(cfg)==pointer:
        check_seed(cfg,gen,proof)
        return {"status":"ALREADY_IMPORTED"}
    run = proof["run_id"]
    book = master_source(gen,proof)
    current = {r["sku"]:r for r in _bound(cfg,gen,proof,load_current(book).values())}
    states = _states(gen,proof)
    if len(current)!=proof["sku_count"] or not set(current)<=states.keys():
        raise ValueError("LITE_MEMBERSHIP_MISMATCH")
    prices = list(history(read_price_history(book),True))
    events = list(history(read_event_history(book),False))
    catalog = load_long_term_official(book) if first else {}
    skus = sorted(set(states)|set(catalog)|{r[0] for r in prices+events})
    initial = path.with_name("init-"+os.urandom(6).hex()+".sqlite") if first else path
    if first:
        _init(initial)
    with transaction(initial) as db:
        if not first:
            if not parent or _head(db)["run_id"]!=parent["run_id"] or parent["date"]>=proof["date"]:
                raise ValueError("LITE_PARENT_CHANGED")
            if _head(db).get("generation_id",parent["run_id"])!=parent.get("generation_id",parent["run_id"]):
                raise ValueError("LITE_REVISION_CHANGED")
        db.execute("INSERT INTO runs VALUES(?,?,?,?,?,?,?)",
                   (run,proof["date"],stamp,1,len(current),json.dumps(pointer),None))
        columns = [r[1] for r in db.execute("PRAGMA table_info(products)")]
        update = ",".join(k+"=excluded."+k for k in columns if k not in ("official_sku","image_path","image_sha256"))
        known = {r[0] for r in db.execute("SELECT official_sku FROM products")}
        rows = []
        lifecycle = []
        for sku in skus:
            row = current.get(sku,catalog.get(sku,{}))
            if sku in current or sku not in known:
                data = product(sku,row)
                extra = {k:row[k] for k in EXTRA if row.get(k) is not None}
                rows.append((*data,json.dumps(extra,ensure_ascii=False,separators=(",",":")),None))
            if sku in states or sku not in known:
                lifecycle.append(_state(sku,states.get(sku,{}),row,run if sku in current else None))
        db.executemany("INSERT INTO products VALUES("+",".join("?" for _ in columns)+") ON CONFLICT(official_sku) DO UPDATE SET "+
            update+",image_path=CASE WHEN image_url=excluded.image_url THEN image_path END,"+
            "image_sha256=CASE WHEN image_url=excluded.image_url THEN image_sha256 END",rows)
        db.executemany("""INSERT INTO sku_state VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(official_sku) DO UPDATE SET
           status=excluded.status,first_seen=excluded.first_seen,last_seen=excluded.last_seen,missing_count=excluded.missing_count,
           last_missing=excluded.last_missing,offline_date=excluded.offline_date,counted_day=excluded.counted_day,
           last_seen_run=coalesce(excluded.last_seen_run,sku_state.last_seen_run)""",lifecycle)
        _translations(db,current,{k:v for k,v in catalog.items() if k not in current})
        added = {"prices":_append(db,"price_events",prices),"events":_append(db,"events",events)}
        validate(db, current, pointer)
        if _digest(gen/"commit.json")!=pointer["manifest_sha256"]:
            raise ValueError("LITE_MANIFEST_CHANGED")
    if first:
        os.link(initial,path)
        initial.unlink()
    return {"status":"COMMITTED","rows":len(current),"added":added}


def validate(db, current, pointer):
    if _head(db)!=pointer or db.execute("PRAGMA foreign_key_check").fetchone() or db.execute("PRAGMA integrity_check").fetchone()[0]!="ok":
        raise ValueError("LITE_INTEGRITY")
    have = {r[0]:tuple(r[:9])+tuple(r[10:-2]) for r in db.execute("SELECT * FROM current_es")}
    want = {sku:product(sku,r) for sku,r in current.items()}
    if have!={k:v[:9]+v[10:] for k,v in want.items()}:
        raise ValueError("LITE_ES_PARITY")
    want_zh = {sku:tuple(row.get(key) if approval(row,key,f,json.loads(want[sku][-1])[f])[0]=="APPROVED"
                         else None for key,f in PROVENANCE_FIELDS.items()) for sku,row in current.items()}
    if {r[0]:tuple(r[1:]) for r in db.execute("SELECT * FROM current_zh")}!=want_zh:
        raise ValueError("LITE_APPROVAL_PARITY")


def check_seed(cfg, gen, proof):
    raw = load_current(master_source(gen,proof))
    with reading(cfg,gen) as db:
        validate(db,{r["sku"]:r for r in _bound(cfg,gen,proof,raw.values())},_head(db))
        data = {r[0]:r for r in db.execute("SELECT * FROM sku_state")}
        for sku, item in _states(gen,proof).items():
            expected = list(_state(sku,item,raw.get(sku,{}),None))
            if expected[4] is not None:
                expected[4]=int(expected[4])
            if sku not in data or tuple(data[sku][:-1])!=tuple(expected[:-1]):
                raise ValueError(f"LITE_STATE_MISMATCH:{sku}")


def records(cfg, gen, proof, *, for_review=False, delivery=False):
    """Read six-table facts, checking the sealed observation and approval evidence."""
    with reading(cfg,gen) as db:
        data = {}
        for item in db.execute("""SELECT p.*,s.first_seen,s.last_seen FROM current_es p
                                   JOIN sku_state s USING(official_sku)"""):
            sku = item["official_sku"]
            extra = json.loads(item["export_fields"])
            row = {k:item[k] for k in ES+["unit_price","raw_tags","discount","first_seen","last_seen"]}
            row.update({k:extra.get(k) for k in EXTRA})
            row.update({k:bool(item[k]) if item[k] is not None else None for k in FLAGS})
            row.update(sku=sku,canonical_id=canonical_id(sku),status="CURRENT",
                       current_price=item["current_cents"]/100 if item["current_cents"] is not None else None,
                       original_price=item["original_cents"]/100 if item["original_cents"] is not None else None,
                       image_path=item["image_path"],image_sha256=item["image_sha256"])
            if json.loads(item["source_hashes"])!=localization_field_source_hashes(row):
                raise ValueError(f"LITE_SOURCE_HASH_CHANGED:{sku}")
            data[sku]=row
        keys = {v:k for k,v in PROVENANCE_FIELDS.items()}
        evidence = {}
        for sku,field,text,status,actor,stamp in db.execute("""SELECT t.official_sku,t.field,t.zh,t.status,t.approved_by,t.approved_at
                FROM translations t JOIN current_es p USING(official_sku)
                WHERE t.source_hash=json_extract(p.source_hashes,'$.'||t.field)"""):
            data[sku][keys[field]]=text
            evidence[sku,field]=(status,actor,stamp)
        if len(evidence)!=6*proof["sku_count"] or len(data)!=proof["sku_count"]:
            raise ValueError("LITE_INCOMPLETE_CURRENT")
    reference = load_current(master_source(gen,proof))
    if set(reference)!=data.keys():
        raise ValueError("LITE_CURRENT_CHANGED")
    result=[]
    originals = {}
    review = delivery and not for_review and cfg["file_pipeline"].get("delivery_review")
    for row in _bound(cfg,gen,proof,(data[k] for k in reference)):
        if review:
            originals[row["sku"]] = dict(row)
        sku = row["sku"]
        expected = reference[sku]
        for k in [*ES,*EXTRA,*FLAGS,*PROVENANCE_FIELDS,"current_price","original_price","unit_price","discount","raw_tags","first_seen","last_seen","canonical_id"]:
            if row.get(k)!=expected.get(k) and not (row.get(k) in ("",None) and expected.get(k) in ("",None)):
                raise ValueError(f"LITE_PROJECTION_CHANGED:{sku}:{k}")
        hashes = localization_field_source_hashes(row)
        for key,field in PROVENANCE_FIELDS.items():
            status, _, by, at = approval(row,key,field,hashes[field])
            if evidence[sku,field]!=(status,by,at):
                raise ValueError(f"LITE_APPROVAL_CHANGED:{sku}:{field}")
            if status!="APPROVED" and not for_review:
                row[key]=None
                row.get("zh_field_provenance",{}).pop(field,None)
        result.append(row)
    if review:
        from ..exporting.lite_delivery import project
        project(cfg, result, originals)
    return tuple(result)


def revise(cfg, pointer, parent, edits):
    gen, proof, _ = _sealed(cfg,pointer)
    raw = load_current(master_source(gen,proof))
    current = {r["sku"]:r for r in _bound(cfg,gen,proof,raw.values())}
    with transaction(database(cfg)) as db:
        if _head(db)["manifest_sha256"]!=parent:
            raise ValueError("LITE_REVISION_CHANGED")
        edited = {item["sku"] for item in edits}
        _translations(db,{k:current[k] for k in edited},{})
        for item in edits:
            key=(item["sku"],item["field"],item["source_hash"],item["target"])
            if not db.execute("""SELECT 1 FROM translations WHERE official_sku=? AND field=? AND source_hash=?
                        AND zh=? AND status='APPROVED'""",key).fetchone():
                raise ValueError("LITE_APPROVAL_MISSING")
        db.execute("UPDATE runs SET evidence=? WHERE run_id=?",(json.dumps(pointer),proof["run_id"]))
        validate(db,current,pointer)


def bind_images(cfg, source, manifest):
    with transaction(database(cfg)) as db:
        pointer = _head(db)
        if pointer.get("generation_id",pointer["run_id"])!=source.source_commit_id:
            raise ValueError("LITE_IMAGE_HEAD_CHANGED")
        changes = []
        for row in source.records:
            sku=row["sku"]
            asset=manifest.records.get(sku)
            path=digest=None
            if (asset and asset.available and asset.source_image_url and asset.source_image_url==row.get("image_url")
                    and "web_placeholder_image_" not in asset.source_image_url.lower()):
                file=Path(asset.master_image_path)
                if not file.is_file() or _digest(file)!=asset.master_hash:
                    raise ValueError(f"LITE_IMAGE_HASH_CHANGED:{sku}")
                path,digest=str(file),asset.master_hash
            changes.append((path,digest,sku,row.get("image_url")))
        result=db.executemany("UPDATE products SET image_path=?,image_sha256=? WHERE official_sku=? AND image_url IS ?", changes)
        if result.rowcount!=len(changes):
            raise ValueError("LITE_IMAGE_SKU_URL_MISMATCH")
        return sum(bool(r[0]) for r in changes)

