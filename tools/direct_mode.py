"""Set the existing POST /am/api/prompt switch without starting ComfyUI or opening the scheduler."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time


def switch(path, action):
    uri = path.resolve(strict=True).as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=3)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT value FROM direct_settings WHERE owner='' ").fetchone()
        settings = json.loads(row[0]) if row else {}
        previous = settings.get("prompt_enabled", 0)
        target = {"pause": 0, "resume": 1, "status": previous}[action]
        if previous != target or (
            "prompt_enabled" not in settings and action != "status"
        ):
            settings["prompt_enabled"] = target
            db.execute(
                "INSERT OR REPLACE INTO direct_settings VALUES('',?)",
                (json.dumps(settings),),
            )
            db.execute(
                "INSERT INTO audit(at,actor,user_id,port,action,detail) VALUES(?, 'local-operator','',NULL,'direct_config',?)",
                (time.time(), json.dumps({"prompt_enabled": target})),
            )
    with closing(sqlite3.connect(uri, uri=True)) as db:
        row = db.execute("SELECT value FROM direct_settings WHERE owner='' ").fetchone()
        if (json.loads(row[0]) if row else {}) != settings:
            raise RuntimeError("Direct API settings changed during verification")
    return {"previous": previous, "prompt_enabled": target}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["pause", "resume", "status"])
    parser.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args()
    cfg = json.loads((args.root / "config.json").read_text(encoding="utf-8-sig"))
    print(  # noqa: T201
        switch(
            args.root / cfg.get("port_leases_db", "port_leases.sqlite3"), args.action
        )
    )
