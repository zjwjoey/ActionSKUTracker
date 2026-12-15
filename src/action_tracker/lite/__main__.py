"""Explicit opt-in tools. Never resolve or modify a production storage target."""
import argparse
import json
import os
from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3

from ..config import ensure_runtime_dirs,load_settings
from ..operations.file_pipeline import _json,_root,read_current
from ..operations.file_services import check_file_command,current_source
from ..services.runtime import RunLock
from .pilot import snapshot,verify,MADRID
from .store import database,publish,check_seed


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("command",choices=["import-file","capture","merge","cache","verify","backup"])
    parser.add_argument("--source",type=Path)
    args=parser.parse_args()
    cfg=load_settings(overlay_paths=[os.environ["ACTION_TRACKER_CONFIG_PROFILE"]])
    path=database(cfg)
    check_file_command(cfg,args)
    ensure_runtime_dirs(cfg)
    lock=RunLock(cfg["paths"]["state"])
    lock.acquire("lite-"+args.command,command=args.command)
    try:
        if args.command=="import-file":
            result=publish(cfg,_json(_root(cfg)/"current.json"))
        elif args.command=="capture":
            from .legacy import capture
            result={"sha256":capture(cfg,args.source.resolve(strict=True))}
        elif args.command=="merge":
            from .legacy import merge
            generation,_,proof=read_current(cfg)
            check_seed(cfg,generation,proof)
            result=merge(cfg,args.source.resolve(strict=True))
        elif args.command=="cache":
            from .cache import import_originals
            result=import_originals(cfg,args.source)
        else:
            generation,_,proof=read_current(cfg)
            check_seed(cfg,generation,proof)
            current_source(cfg)
            with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as db:
                result={"counts":verify(db),"bytes":path.stat().st_size,"generation":generation.name,
                        "images":db.execute("SELECT count(*) FROM current_es WHERE image_path IS NOT NULL").fetchone()[0],
                        "current_zh":dict(db.execute("""SELECT t.status,count(*) FROM translations t JOIN current_es p
                         USING(official_sku) WHERE t.source_hash=json_extract(p.source_hashes,'$.'||t.field) GROUP BY t.status"""))}
                if args.command=="backup":
                    folder=path.parent/"recovery"
                    if folder.resolve()!=folder:
                        raise ValueError("LITE_BACKUP_ALIAS")
                    folder.mkdir(exist_ok=True)
                    result["archive"]=snapshot(db,folder,datetime.now(MADRID).date().isoformat())
        print(json.dumps(result,ensure_ascii=False))
    finally:
        lock.release()


if __name__=="__main__":
    main()

