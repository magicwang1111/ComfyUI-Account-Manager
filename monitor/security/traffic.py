"""Route inventory, bounded local admission counters and independent audit export."""

import asyncio
from collections import Counter, OrderedDict
from datetime import datetime, timezone, timedelta
import json
import logging
from threading import Lock
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS routes(port INTEGER,route TEXT,category TEXT,PRIMARY KEY(port,route));
CREATE TABLE IF NOT EXISTS cursor_state(id INTEGER PRIMARY KEY,last INTEGER);
"""


def category(path):
    from .http import PUBLIC

    if path in PUBLIC:
        return (
            "signed"
            if path.startswith(
                ("/am/admin", "/account-manager/internal", "/account-manager/agent")
            )
            else "login"
        )
    path = "/" + path.removeprefix("/api/").lstrip("/")
    if path.startswith(
        (
            "/am/admin",
            "/manager",
            "/customnode",
            "/snapshot",
            "/comfyui_manager",
            "/externalmodel",
            "/register",
            "/free",
            "/api_key",
            "/system/config",
        )
    ):
        return "administrator"
    if path.startswith(
        ("/assets/", "/extensions/", "/scripts/", "/fonts/", "/locales/")
    ):
        return "static"
    if path.startswith(
        (
            "/jobs",
            "/view",
            "/history",
            "/queue",
            "/upload",
            "/assets",
            "/am/uploads",
            "/llm/agent-tasks",
        )
    ):
        return "owner"
    if path in ("/prompt", "/am/api/prompt", "/interrupt", "/ws", "/", "/object_info"):
        return "editor"
    return "unclassified"


def inventory(store, port, rows):
    with store.db(True) as db:
        db.execute("DELETE FROM routes WHERE port=?", (port,))
        db.executemany(
            "INSERT OR REPLACE INTO routes VALUES(?,?,?)",
            [(port, *row) for row in rows],
        )


def audit(store):
    folder = store.root / "security-audit"
    folder.mkdir(exist_ok=True, mode=0o700)
    now = time.time()
    with store.db() as db:
        start = db.execute("SELECT coalesce(max(last),0) FROM cursor_state").fetchone()[
            0
        ]
        rows = db.execute(
            "SELECT * FROM events WHERE id>? ORDER BY id LIMIT 2000",
            (start,),
        ).fetchall()
        retention = store.policy(db)["retention"]
    # Keep the cursor behind in-flight password checks until outcome() commits.
    for index, row in enumerate(rows):
        if row["kind"] == "attempt" and row["at"] > now - 300:
            rows = rows[:index]
            break
    if not rows:
        return
    groups = {}
    for r in rows:
        date = datetime.fromtimestamp(r["at"], timezone(timedelta(hours=8))).date()
        groups.setdefault(date, []).append(
            json.dumps(dict(r), ensure_ascii=False) + "\n"
        )
    for day, lines in groups.items():
        with (folder / f"events-{day}.jsonl").open("a", encoding="utf8") as f:
            f.writelines(lines)
    cutoff = now - retention * 86400
    with store.db(True) as db:
        db.execute("INSERT OR REPLACE INTO cursor_state VALUES(1,?)", (rows[-1]["id"],))
        db.execute(
            "DELETE FROM events WHERE id IN (SELECT id FROM events WHERE at<? AND id<? LIMIT 2000)",
            (cutoff, rows[-1]["id"]),
        )
        for table, col in [
            ("sessions", "until"),
            ("bans", "until"),
            ("invites", "expires"),
            ("challenges", "expires"),
        ]:
            db.execute(f"DELETE FROM {table} WHERE {col}<?", (now,))
        db.execute(
            "DELETE FROM authenticated WHERE sid NOT IN (SELECT id FROM sessions)"
        )
        db.execute("DELETE FROM devices WHERE until<?", (cutoff,))
        db.execute("DELETE FROM device_info WHERE device NOT IN (SELECT id FROM devices)")
        db.execute("DELETE FROM trusted WHERE until<?", (now,))
    for path in folder.glob("events-????-??-??.jsonl"):
        if path.stat().st_mtime < cutoff:
            path.unlink()


async def audit_loop(store):
    while True:
        try:
            await asyncio.to_thread(audit, store)
        except Exception:
            logging.getLogger(__name__).error("Security audit export unavailable")
        await asyncio.sleep(15)


class Traffic:
    def __init__(self):
        self.active = Counter()
        self.rates = OrderedDict()
        self.recent = OrderedDict()
        self.recent_lock = Lock()

    def acquire(self, request, p, admin, path):
        from . import Denied

        uid = request["user_id"]
        bucket = (
            "admin_rpm"
            if admin
            else "static_rpm"
            if category(request.path) == "static"
            else "rpm"
        )
        key = (uid, bucket, int(time.monotonic() // 60))
        self.rates[key] = self.rates.get(key, 0) + 1
        if len(self.rates) > 8192:
            self.rates.popitem(last=False)
        if self.rates[key] > p[bucket] and p["mode"] != "observe":
            raise Denied("request_rate", 429)
        kind = None
        if request.headers.get("Upgrade", "").lower() == "websocket":
            kind = "ws"
        elif request.method in ("POST", "PUT") and path.startswith(
            ("upload/", "assets", "easyuse/upload/")
        ):
            kind = "uploads"
        elif path in ("view", "vhs/viewvideo", "viewvideo") and (
            "Range" in request.headers
            or request.query.get("filename", "")
            .lower()
            .endswith((".mp4", ".webm", ".mov"))
        ):
            kind = "streams"
        if kind:
            pair = (uid, kind)
            if self.active[pair] >= p[kind] and p["mode"] != "observe":
                raise Denied(kind + "_limit", 429)
            self.active[pair] += 1

            def release(task):
                self.active[pair] -= 1
                if not self.active[pair]:
                    del self.active[pair]

            asyncio.current_task().add_done_callback(release)

    def record(self, store, ctx, name, reason, route):
        key = (ctx["ip"], name, reason, route)
        now = time.monotonic()
        with self.recent_lock:
            if now - self.recent.get(key, -60) < 30:
                return
            self.recent[key] = now
            if len(self.recent) > 4096:
                self.recent.popitem(last=False)
        with store.db(True) as db:
            store.log(db, ctx, reason, name, route)
