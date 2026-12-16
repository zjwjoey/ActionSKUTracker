"""Regression tests for isolated publication, readback and safety boundaries."""
from pathlib import Path
from types import SimpleNamespace
import json
import sqlite3

import pytest

from action_tracker.lite import store
from action_tracker.lite.legacy import _identity, _merge_history
from action_tracker.lite.pilot import approval
from action_tracker.operations import file_pipeline as fp
from action_tracker.services.hashing import localization_field_source_hash


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    cfg = dict(project_root=tmp_path,file_pipeline={"enabled":True,"lite_database":True},
               storage={"mode":"EXCEL_PRIMARY"}, sqlite_backup_v1={"enabled":False},
               browser={"profile_dir":tmp_path/"profile"}, paths={"snapshots":tmp_path/"snapshots"})
    rows = {"123":dict(sku="123",name_es="Vaso",name_zh="杯子",cat1_es="Hogar",cat2_es="Menaje",
                       spec_es=None,details_es=None,desc_es=None,current_price=0.99,canonical_id="ACT0000123",
                       first_seen="2026-12-10",last_seen="2026-12-10",image_url="https://asset.action.com/123")}
    states={"123":dict(last_status="ACTIVE",missing_count="0")}
    monkeypatch.setattr(store,"_states",lambda *a:states)
    monkeypatch.setattr(store,"master_source",lambda *a:None)
    monkeypatch.setattr(store,"load_current",lambda *a:rows)
    monkeypatch.setattr(store,"load_long_term_official",lambda *a:{})
    monkeypatch.setattr(store,"read_price_history",lambda *a:[])
    monkeypatch.setattr(store,"read_event_history",lambda *a:[])
    monkeypatch.setattr(store,"review_collection",lambda *a,**kw:(SimpleNamespace(state="COLLECTION_OK"),[]))
    def stage(day,ok=True):
        run=day+"_0123456789ab"
        directory=fp._root(cfg)/"generations"/run
        snap=cfg["paths"]["snapshots"]/day/run
        snap.mkdir(parents=True)
        for name in fp._FILES.values():
            file=directory/name
            file.parent.mkdir(exist_ok=True,parents=True)
            file.write_bytes(b"evidence")
        fp._write_json(snap/"run_report.json",dict(run_id=run,run_date=day,dry_run=False,commit_status="FULL_COMMIT",
                            observation_complete=True,today_sku=1,finished_at=day+"T12:00:00+01:00"))
        fp._write_json(snap/"qa_report.json",dict(state="PASS" if ok else "FAIL",passed=ok))
        (snap/"products_normalized.csv").write_bytes(b"123")
        proof=dict(contract=fp._CONTRACT,date=day,run_id=run,sku_count=1,
                   files={k:fp._digest(directory/k) for k in fp._FILES.values()},
                   snapshot_files={k:fp._digest(snap/k) for k in fp._SNAPSHOT_FILES})
        fp._write_json(directory/"commit.json",proof)
        pointer=dict(run_id=run,contract=fp._CONTRACT,manifest_sha256=fp._digest(directory/"commit.json"))
        return pointer,proof
    return cfg,rows,stage


def test_daily_commit_and_qa_failure_are_atomic(scenario):
    cfg,rows,stage=scenario
    with pytest.raises(FileNotFoundError):
        fp.read_current(cfg)
    ptr,proof=stage("2026-12-10")
    assert store.publish(cfg,ptr)["rows"]==1
    assert store.publish(cfg,ptr)["status"]=="ALREADY_IMPORTED"
    g,_,p=fp.read_current(cfg)
    store.check_seed(cfg,g,p)
    assert store.records(cfg,g,p)[0]["name_zh"] is None
    assert store.records(cfg,g,p,for_review=True)[0]["name_zh"]=="杯子"
    with pytest.raises(ValueError,match="QA_BLOCKED"):
        store.publish(cfg,stage("2026-12-11",False)[0],proof)
    rows["123"]["current_price"]=0
    with pytest.raises(sqlite3.IntegrityError):
        store.publish(cfg,stage("2026-12-12")[0],proof)
    assert store.head(cfg)==ptr
    rows["123"]["current_price"]=1.29
    store.publish(cfg,stage("2026-12-13")[0],proof)
    with store.reading(cfg) as db:
        assert db.execute("SELECT count(*) FROM runs").fetchone()[0]==2
        assert db.execute("SELECT current_cents FROM current_es").fetchone()[0]==129
    with pytest.raises(ValueError,match="HEAD_CHANGED"):
        store.records(cfg,g,p)


def test_wrong_source_never_promoted_or_exported(scenario):
    cfg,rows,stage=scenario
    ptr,proof=stage("2026-12-10")
    store.publish(cfg,ptr)
    g,_,p=fp.read_current(cfg)
    with store.transaction(store.database(cfg)) as db:
        db.execute("UPDATE products SET name_es='Otro'")
    with pytest.raises(ValueError,match="SOURCE_HASH_CHANGED"):
        store.records(cfg,g,p)


def test_approval_time_and_bound_field(scenario):
    _,rows,_=scenario
    row=rows["123"]
    digest=localization_field_source_hash(row,"name")
    meta=dict(source_hash=digest,review_status="APPROVED",freshness_status="CURRENT",value=row["name_zh"],approved_by="agent:test")
    row["zh_field_provenance"]={"name":meta}
    assert approval(row,"name_zh","name",digest)[0]=="REVIEW"
    meta["approved_at"]="2026-12-13T10:00:00+01:00"
    assert approval(row,"name_zh","name",digest)[0]=="APPROVED"
    assert approval(row,"name_zh","name","changed")[0]=="REVIEW"


def test_history_multiplicity_replay_and_mutation(scenario):
    cfg,_,stage=scenario
    store.publish(cfg,stage("2026-12-10")[0])
    with store.transaction(store.database(cfg)) as db:
        prices=[["123","2026-10-01","DOWN",1.2,0.99]]*2
        assert _merge_history(db,"price_events",prices)==2
        assert _merge_history(db,"price_events",prices)==0
        with pytest.raises(ValueError,match="HISTORY_CHANGED"):
            store._append(db,"price_events",[("123","2026-10-01",1,"DOWN",120,95,None)])


def test_bound_images_and_no_placeholder(scenario,tmp_path):
    cfg,_,stage=scenario
    ptr,_=stage("2026-12-10")
    store.publish(cfg,ptr)
    g,_,proof=fp.read_current(cfg)
    source=SimpleNamespace(source_commit_id=g.name,records=store.records(cfg,g,proof))
    image=tmp_path/"123.png"
    image.write_bytes(b"image")
    asset=SimpleNamespace(available=True,source_image_url=source.records[0]["image_url"],
                          master_image_path=str(image),master_hash=fp._digest(image))
    manifest=SimpleNamespace(records={"123":asset})
    assert store.bind_images(cfg,source,manifest)==1
    image.write_bytes(b"changed")
    with pytest.raises(ValueError,match="IMAGE_HASH_CHANGED"):
        store.bind_images(cfg,source,manifest)
    asset.source_image_url="other"
    assert store.bind_images(cfg,source,manifest)==0


def test_legacy_requires_quiescence(tmp_path):
    original=tmp_path/"primary.sqlite"
    original.write_bytes(b"source")
    Path(str(original)+"-wal").write_bytes(b"pending")
    with pytest.raises(ValueError,match="NOT_QUIESCENT"):
        _identity(original)



def test_verified_webp_reuse_requires_exact_path_and_digest(tmp_path):
    from PIL import Image
    from action_tracker.images.assets import ImageAssetRecord
    from action_tracker.images.sync import _bound_original
    file=tmp_path/"123.webp"
    Image.new("RGB",(40,20),"blue").save(file,"WEBP")
    sha=fp._digest(file)
    asset=ImageAssetRecord(sku="123",master_format="WEBP",master_image_path=str(file),
         master_hash=sha,source_hash=sha,source_width=40,source_height=20,download_status="AVAILABLE",
         normalize_status="PASS",qa_status="PASS")
    row={"_verified_original":(str(file),sha)}
    assert _bound_original(row,asset)
    assert not _bound_original({},asset)
    assert not _bound_original({"_verified_original":(str(file),"wrong")},asset)
    file.write_bytes(b"changed")
    assert not _bound_original(row,asset)



@pytest.mark.parametrize("code",[401,403,429,200])
def test_image_challenge_stops_batch_without_retry(code):
    from urllib.error import HTTPError
    from action_tracker.images.service import _guarded_download
    calls=[]
    def blocked(url,timeout):
        calls.append(url)
        if code==200:
            return b"<html>challenge"
        raise HTTPError(url,code,"blocked",{},None)
    guard=_guarded_download(blocked)
    for url in ("first","next"):
        with pytest.raises(PermissionError):
            guard(url,5)
    assert guard.interrupted.is_set() and calls==["first"]



@pytest.mark.parametrize("pages,ok",[([[],[],[]],False),([[{"sku":"1"}]]*3,False),([[],[{"sku":"2"}]],True)])
def test_zero_or_repeated_page_cannot_claim_coverage(pages,ok,monkeypatch):
    from action_tracker.monitor import listing
    remaining=iter(pages)
    page=SimpleNamespace(evaluate=lambda _:next(remaining),wait_for_timeout=lambda _:None)
    assert bool(listing._read_rendered_cards(page,{"1":object()}))==ok


def test_known_empty_page_marks_category_incomplete(monkeypatch):
    from action_tracker.monitor import listing
    page=SimpleNamespace(evaluate=lambda _:[],wait_for_timeout=lambda _:None,
                         wait_for_selector=lambda *a,**kw:None)
    browser=SimpleNamespace(page=page,goto=lambda _:True,sleep=lambda:None)
    monkeypatch.setattr(listing,"_detect_max_page",lambda _:2)
    monkeypatch.setattr(listing,"_grid_ok",lambda _:True)
    cards=iter([[{"sku":"1"}],[],[],[]])
    page.evaluate=lambda _:next(cards)
    items,ok=listing.scan_category(browser,"multimedia","https://example.invalid/",include_coverage=True)
    assert len(items)==1 and not ok



def test_historical_identity_requires_sealed_catalog_and_matching_state():
    from contextlib import closing
    from action_tracker.operations.file_release import verified_historical_skus

    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE products(official_sku TEXT PRIMARY KEY);
            CREATE TABLE sku_state(official_sku TEXT, first_seen TEXT, last_seen TEXT,
                                   status TEXT, last_seen_run TEXT);
        """)
        catalog = {}
        for sku in "123456789":
            db.execute("INSERT INTO products VALUES(?)", (sku,))
            first = "2026-01-09" if sku != "8" else "2026-06-01"
            last = "2026-02-02" if sku != "9" else "2026-02-31"
            db.execute("INSERT INTO sku_state VALUES(?,?,?,?,?)",
                       (sku, first, last, "UNKNOWN" if sku == "5" else "HISTORICAL",
                        "run" if sku == "6" else None))
            if sku != "2":
                catalog[sku] = dict(sku=sku, identity_type="OFFICIAL_SKU",
                                    first_seen=first, last_seen=last)
        catalog["3"]["identity_type"] = "UNMATCHED"
        catalog["4"]["last_seen"] = "2026-02-03"
        db.execute("DELETE FROM products WHERE official_sku='7'")
        assert verified_historical_skus(db, catalog) == {"1"}


@pytest.mark.parametrize("field,old,new,risk", [
    ("cat2", "", "家居", "CATEGORY"),
    ("name", "拖鞋", "女童及踝拖鞋", "AUDIENCE"),
    ("details", "25毫米", "26毫米", "NUMBERS"),
    ("details", "125（原文单位未注明）", "125克", "UNITS"),
    ("spec", "XL", "M", "SIZE"),
    ("description", "带USB", "带USB-C", "TECH"),
    ("name", "水杯", "杯子", None),
    ("cat1", "灯", "灯", None),
])
def test_proxy_correction_risk_floor(field, old, new, risk):
    from action_tracker.operations.file_localization import owner_review_reason
    assert owner_review_reason(field, old, new) == risk


def test_sitemap_denied_never_reads_previous_dom():
    from action_tracker.monitor.sitemap import fetch_sitemap
    session = SimpleNamespace(goto=lambda *args, **kwargs: False,
                              page=SimpleNamespace(content=lambda: pytest.fail("read stale page")))
    with pytest.raises(RuntimeError, match="SITEMAP_NAVIGATION_DENIED"):
        fetch_sitemap(session, "https://example.invalid/sitemap.xml")


def test_sitemap_success_keeps_real_ids():
    from action_tracker.monitor.sitemap import fetch_sitemap
    session = SimpleNamespace(goto=lambda *args, **kwargs: True,
                              page=SimpleNamespace(content=lambda: "<urlset><url><loc>https://example.invalid/p/123/</loc></url></urlset>"))
    assert fetch_sitemap(session, "https://example.invalid/sitemap.xml").sku_set == {"123"}

def test_delivery_review_pinned_and_expiring(tmp_path):
    import hashlib
    from datetime import datetime, timedelta, timezone
    from action_tracker.exporting.lite_delivery import load_review
    now = datetime.now(timezone.utc)
    path = tmp_path / "review.json"
    opt = {"path": path.name}
    cfg = {"project_root": tmp_path, "file_pipeline": {"delivery_review": opt}}
    for delta in (1, -1):
        path.write_text(json.dumps(dict(contract="LITE_DISPLAY_REVIEW_V1", approved_by="agent:test",
            approved_at=(now-timedelta(days=2)).isoformat(), expires_at=(now+timedelta(days=delta)).isoformat())))
        opt["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        if delta > 0:
            assert load_review(cfg)["approved_by"] == "agent:test"
        else:
            with pytest.raises(ValueError, match="EXPIRED"):
                load_review(cfg)
    path.write_text("{}")
    with pytest.raises(ValueError, match="HASH_MISMATCH"):
        load_review(cfg)


@pytest.mark.parametrize("change", ["none", "source", "before", "target", "expired", "qa", "untracked"])
def test_delivery_conflict_is_display_only(monkeypatch, change):
    from action_tracker.exporting import lite_delivery as delivery
    from action_tracker.operations import file_localization as fl
    raw = dict(sku="123", name_es="Mesa", cat1_es="Casa", cat2_es="Mesas", spec_es=None, details_es=None, desc_es="Rojo", desc_zh=None)
    r = dict(raw, zh_field_provenance={})
    t = "红色"
    h = delivery.value_hash
    item = dict(sku="123", field="desc_zh", target=t, kind="TRACKED", id="a", reason="conflict",
                context=delivery.localization_source_hash(raw), before=h(None), after=h(t),
                source=localization_field_source_hash(raw, "description"))
    review = dict(fields=[item], prices=[], enums=[], approved_at="2026-01-01", approved_by="agent:test")
    monkeypatch.setattr(delivery, "load_review", lambda cfg: review)
    monkeypatch.setattr(delivery, "conflict_tracking_from_config", lambda cfg: True)
    monkeypatch.setattr(delivery, "pending_conflict_report", lambda *a: dict(entries=[] if change=="untracked" else
        [dict(sku="123", field="desc_zh", entry_id="a", requires_recheck=change=="expired")]))
    monkeypatch.setattr(fl, "KnowledgeLoader", lambda p: SimpleNamespace(load=lambda: {}))
    monkeypatch.setattr(fl, "LocalizationEngine", lambda **kw: None)
    monkeypatch.setattr(fl, "field_qa", lambda *a: {"overall_ready": change != "qa"})
    if change == "source":
        raw["desc_es"] = "Verde"
    elif change == "before":
        raw["desc_zh"] = "原译"
    elif change == "target":
        item["target"] = "改译"
    args = (dict(paths=dict(dictionary_baseline=".")), [r], {"123": raw})
    if change != "none":
        with pytest.raises(ValueError, match="DELIVERY_"):
            delivery.project(*args)
        assert not r["desc_zh"]
    else:
        assert delivery.project(*args)[0]["desc_zh"] == t
        assert raw["desc_zh"] is None
        assert r["zh_field_provenance"]["description"]["tracking_id"] == "a"
