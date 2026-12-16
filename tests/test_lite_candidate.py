"""Tests for an isolated SQLite candidate only."""
import json
import sqlite3
from pathlib import Path

import pytest

from action_tracker.services.hashing import localization_field_source_hashes
from lite.review import transaction, change_source, propose, approve
from lite.pilot import snapshot, verify


@pytest.fixture
def candidate(tmp_path):
    path = tmp_path / "test.sqlite"
    db = sqlite3.connect(path)
    db.executescript((Path(__file__).parents[1] / "src/action_tracker/lite/schema.sql").read_text(encoding="utf-8-sig"))
    data = dict(name_es="Vaso", cat1_es="Hogar", cat2_es=None, spec_es=None, desc_es=None, details_es=None)
    hashes = json.dumps(localization_field_source_hashes(data))
    with db:
        db.execute("INSERT INTO runs VALUES ('test','2026-12-13','2026-12-13T10:00:00+00:00',1,1,'fixture',NULL)")
        db.executemany("INSERT INTO products(official_sku,name_es,cat1_es,source_hashes) VALUES(?,'Vaso','Hogar',?)",
                       [('1',hashes), ('2',hashes)])
        db.executemany("INSERT INTO sku_state(official_sku,status,last_seen_run) VALUES(?,'ACTIVE',?)",
                       [('1','test'), ('2',None)])
    db.close()
    return path


def test_approval_identity_and_stale(candidate):
    with transaction(candidate) as db:
        assert len(list(db.execute("SELECT * FROM current_es"))) == 1
        digest = propose(db,'1','name','水杯')
        assert db.execute("SELECT name_zh FROM current_zh").fetchone()[0] is None
        for person,value in (("",'水杯'),('unit-test','量杯')):
            with pytest.raises(ValueError):
                approve(db,'1','name',digest,value,person)
        approve(db,'1','name',digest,'水杯','unit-test')
        assert db.execute("SELECT name_zh FROM current_zh").fetchone()[0]=='水杯'
        change_source(db,'1','cat1','Cocina')
        assert db.execute("SELECT name_zh FROM current_zh").fetchone()[0]=='水杯'
        change_source(db,'1','name','Vaso de café')
        assert db.execute("SELECT name_zh FROM current_zh").fetchone()[0] is None
        assert db.execute("SELECT status FROM translations").fetchone()[0]=='STALE'


def test_constraints_and_rollback(candidate):
    with pytest.raises(sqlite3.IntegrityError):
        with transaction(candidate) as db:
            db.execute("INSERT INTO events VALUES('1','2026-12-13',1,'NEW',NULL,NULL,NULL)")
            db.execute("INSERT INTO events VALUES('1','2026-12-13',1,'NEW',NULL,NULL,NULL)")
    with transaction(candidate) as db:
        assert db.execute("SELECT count(*) FROM events").fetchone()[0]==0
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO events VALUES('3','2026-12-13',1,'NEW',NULL,NULL,NULL)")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO translations VALUES('1','name','digest','水杯','APPROVED',NULL,NULL,NULL)")


def test_backup_once_and_low_space(candidate,monkeypatch):
    import shutil
    from types import SimpleNamespace
    db = sqlite3.connect(candidate)
    try:
        result=snapshot(db,candidate.parent,'2026-12-13')
        assert result['restored']==verify(db)
        with pytest.raises(FileExistsError):
            snapshot(db,candidate.parent,'2026-12-13')
        monkeypatch.setattr(shutil,'disk_usage',lambda _:SimpleNamespace(free=0))
        with pytest.raises(OSError,match='LOW_SPACE'):
            snapshot(db,candidate.parent,'2026-12-14')
        assert not (candidate.parent/'2026-12-14.zip').exists()
    finally:
        db.close()
