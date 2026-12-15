"""One-time, read-only bridge from a quiescent PRIMARY. No WAL is ever ignored."""
from collections import Counter, defaultdict
from contextlib import closing
import gzip
import hashlib
import json
from pathlib import Path
import sqlite3

from .store import database, head, _head
from .review import transaction
from .pilot import approval, cents, ES
from ..localization.release_gate import PROVENANCE_FIELDS
from ..services.hashing import localization_field_source_hashes

QUERIES = {
    "head":"SELECT commit_id,run_id,committed_at FROM commit_batches WHERE status='COMMITTED' ORDER BY committed_at DESC LIMIT 1",
    "products":"SELECT official_sku,name_es,unit_price_raw,product_url,image_url,current_price,original_price,raw_badges,action_new_badge,promotion_active,sustainable_badge FROM products",
    "es":"SELECT official_sku,name,cat1,cat2,spec,description,details FROM product_localizations WHERE language='es'",
    "zh":"SELECT official_sku,field_name,value,review_status,source_hash,approved_by,approved_at,freshness_status FROM localization_field_provenance WHERE language='zh'",
    "prices":"SELECT official_sku,observed_at,change_type,old_price,new_price FROM price_history ORDER BY id",
    "events":"SELECT official_sku,occurred_at,event_type,old_value,new_value,evidence FROM event_history ORDER BY id",
    "lifecycle":"SELECT official_sku,first_seen_date,last_seen_date,current_status,missing_count,last_missing_date,offline_date,last_state_observation_date FROM lifecycle_state",
    "runs":"SELECT run_id,run_date,ended_at,status,qa_state,dry_run FROM runs",
}


def _identity(source):
    for suffix in ("-wal","-journal"):
        side = Path(str(source)+suffix)
        if side.exists() and side.stat().st_size:
            raise ValueError("LEGACY_NOT_QUIESCENT")
    st = source.stat()
    return st.st_ino, st.st_size, st.st_mtime_ns


def capture(cfg, source):
    path = database(cfg).parent / "legacy-business.json.gz"
    path.parent.mkdir(parents=True,exist_ok=True)
    before = _identity(source)
    with closing(sqlite3.connect(source.as_uri()+"?mode=ro&immutable=1",uri=True)) as old:
        old.execute("PRAGMA query_only=1")
        old.execute("PRAGMA mmap_size=268435456")
        with gzip.open(path,"xt",encoding="utf8",compresslevel=3) as out:
            for key,query in QUERIES.items():
                n = 0
                for n,row in enumerate(old.execute(query),1):
                    out.write(json.dumps([key,*row],ensure_ascii=False,separators=(",",":"))+"\n")
                print(key,n,flush=True)
    if _identity(source)!=before:
        raise ValueError("LEGACY_CHANGED")
    digest=hashlib.sha256(path.read_bytes()).hexdigest()
    with path.with_suffix(".sha256").open("x",encoding="ascii") as f:
        f.write(digest)
    return digest


def load_capture(path):
    digest=hashlib.sha256(path.read_bytes()).hexdigest()
    if digest!=path.with_suffix(".sha256").read_text(encoding="ascii"):
        raise ValueError("LEGACY_ARCHIVE_CHANGED")
    rows=defaultdict(list)
    with gzip.open(path,"rt",encoding="utf8") as f:
        for line in f:
            key,*data=json.loads(line)
            rows[key].append(data)
    if set(rows)!=set(QUERIES) or len(rows["head"])!=1:
        raise ValueError("LEGACY_INCOMPLETE")
    return digest,rows


def _merge_history(db, table, data):
    # Compare multisets: equal records on the same date may be distinct observations.
    price=table=="price_events"
    old=Counter()
    position=Counter()
    for sku,day,seq,kind,a,b,note in db.execute("SELECT * FROM "+table):
        position[sku,day]=max(position[sku,day],seq)
        old[sku,day,kind,a,b]+=1
    added=[]
    for row in data:
        sku,date,kind,a,b,*other=row
        day=date[:10]
        if price:
            a,b=cents(a),cents(b)
        else:
            a,b=(str(x) if x not in ("",None) else None for x in (a,b))
        key=sku,day,kind,a,b
        if old[key]:
            old[key]-=1
            continue
        position[sku,day]+=1
        added.append((sku,day,position[sku,day],kind,a,b,None if price else other[0]))
    db.executemany("INSERT INTO "+table+" VALUES(?,?,?,?,?,?,?)",added)
    return len(added)


def merge(cfg, archive):
    """Import the pre-cutover business subset without superseding a newer observation."""
    digest,data=load_capture(archive)
    identity=head(cfg)
    products={r[0]:r[1:] for r in data["products"]}
    sources={r[0]:dict(zip(ES[:6],r[1:])) for r in data["es"]}
    total=Counter()
    with transaction(database(cfg)) as db:
        row=db.execute("SELECT warnings,business_day FROM runs WHERE run_id=?",(identity["run_id"],)).fetchone()
        if not row or _head(db)!=identity:
            raise ValueError("LEGACY_TARGET_CHANGED")
        previous=json.loads(row[0] or "{}")
        if previous.get("legacy")==digest:
            return {"status":"ALREADY_IMPORTED","sha256":digest}
        if previous.get("legacy") or data["head"][0][0][:10]>row[1]:
            raise ValueError("LEGACY_INPUT_CHANGED_OR_NEWER")
        current={r[0] for r in db.execute("SELECT official_sku FROM current_es")}
        all_ids={r[0] for r in db.execute("SELECT official_sku FROM products")}
        if not products.keys()<=all_ids:
            raise ValueError("LEGACY_SKUS_NOT_IN_CATALOG")
        historical=products.keys()-current
        for sku in historical:
            name,unit,url,image,price,original,tags,badge,promo,sustainable=products[sku]
            es=sources.get(sku,{k:None for k in ES[:6]})
            if not es["name_es"]:
                es["name_es"]=name
            db.execute("""UPDATE products SET name_es=?,cat1_es=?,cat2_es=?,spec_es=?,desc_es=?,details_es=?,
                product_url=?,image_url=?,unit_price=?,current_cents=?,original_cents=?,raw_tags=?,
                is_new_badge=?,promotion=?,sustainable=?,source_hashes=? WHERE official_sku=?""",
                (*[es[k] for k in ES[:6]],url,image,unit,cents(price),cents(original),tags,badge,promo,sustainable,
                 json.dumps(localization_field_source_hashes(es),separators=(",",":")),sku))
        fields={f:k for k,f in PROVENANCE_FIELDS.items()}
        hashes={r[0]:json.loads(r[1]) for r in db.execute("SELECT official_sku,source_hashes FROM products")}
        active={(r[0],r[1],r[2]):r[3] for r in db.execute("SELECT official_sku,field,source_hash,zh FROM translations")}
        values=[]
        for sku,field,value,review,source,actor,at,fresh in data["zh"]:
            if field not in fields or not source or not value or sku not in hashes:
                total["outside_or_empty"]+=1
                continue
            meta=dict(value=value,source_hash=source,review_status=review,approved_by=actor,approved_at=at,freshness_status=fresh)
            same=source==hashes[sku][field]
            if sku in current and same:
                total["covered_current" if active.get((sku,field,source))==value else "superseded_current"]+=1
                continue
            status,why,by,stamp=approval({fields[field]:value,"zh_field_provenance":{field:meta}},fields[field],field,source)
            if not same:
                status,why="STALE","ARCHIVED_SOURCE"
            total[status]+=1
            values.append((sku,field,source,value,status,by,stamp,why))
        db.executemany("""INSERT INTO translations VALUES(?,?,?,?,?,?,?,?)
          ON CONFLICT(official_sku,field,source_hash) DO UPDATE SET zh=excluded.zh,status=excluded.status,
          approved_by=excluded.approved_by,approved_at=excluded.approved_at,reason=excluded.reason
          WHERE translations.reason='HISTORICAL'""",values)
        total["added_prices"]=_merge_history(db,"price_events",data["prices"])
        total["added_events"]=_merge_history(db,"events",data["events"])
        total["historical_products"]=len(historical)
        total["prior_runs"]=len(data["runs"])
        total["old_products"]=len(products)
        total["old_prices"]=len(data["prices"])
        total["old_events"]=len(data["events"])
        total["old_zh_fields"]=len(data["zh"])
        previous.update(legacy=digest,legacy_head=data["head"][0][0],summary=dict(total))
        db.execute("UPDATE runs SET warnings=? WHERE run_id=?",(json.dumps(previous),identity["run_id"]))
        if db.execute("PRAGMA foreign_key_check").fetchone() or db.execute("PRAGMA integrity_check").fetchone()[0]!="ok":
            raise ValueError("LEGACY_MERGE_INTEGRITY")
    return previous

