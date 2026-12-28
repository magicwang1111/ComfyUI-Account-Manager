import hashlib
import secrets
import time

from .source import matches

SCHEMA = """
CREATE TABLE IF NOT EXISTS devices(id TEXT PRIMARY KEY,uid TEXT,name TEXT,label TEXT,ip TEXT,
    created REAL,until REAL,last REAL,state TEXT,proof TEXT,scope TEXT DEFAULT '',note TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS device_owner ON devices(uid,created);
CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY,uid TEXT,name TEXT,admin INTEGER,device TEXT,
    ip TEXT,ports TEXT,created REAL,last REAL,until REAL,program INTEGER);
CREATE INDEX IF NOT EXISTS session_owner ON sessions(uid,until);
"""


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def cookie(uid):
    return "am_device_" + digest(uid)[:16]


def label(agent):
    os = next(
        (
            x
            for x in ("Android", "iPhone", "Windows", "Macintosh", "Linux")
            if x in agent
        ),
        "Other",
    )
    browser = next(
        (x for x in ("Edg", "Firefox", "Chrome", "Safari") if x + "/" in agent), "Other"
    )
    return f"{os} / {browser}"


class Identity:
    def valid_device(self, row, ctx, p, now):
        return (
            row
            and row["state"] == "active"
            and row["until"] > now
            and row["last"] > now - p["idle_days"] * 86400
            and (not row["scope"] or matches(ctx["ip"], row["scope"].split()))
            and (not p["bind_ip"] or row["ip"] == ctx["ip"])
        )

    def issue(
        self,
        ctx,
        uid,
        name,
        admin,
        cookies,
        agent,
        sid,
        ttl,
        program=False,
        enroll=False,
    ):
        from . import Denied

        now = time.time()
        key = cookie(uid)
        proof = digest(cookies.get(key, ""))
        with self.db(True) as db:
            p = self.check_user(db, ctx, uid, admin)
            strict = p["mode"] != "observe"
            if program and strict and not p["program"]:
                raise Denied("program_disabled")
            row = db.execute(
                "SELECT * FROM devices WHERE uid=? AND proof=?", (uid, proof)
            ).fetchone()
            credential = None
            if (
                row
                and row["state"] == "approved"
                and row["until"] > now
                and row["ip"] == ctx["ip"]
            ):
                credential = secrets.token_urlsafe(48)
                db.execute(
                    "UPDATE devices SET proof=?,state='active',last=? WHERE id=?",
                    (digest(credential), now, row["id"]),
                )
                row = db.execute(
                    "SELECT * FROM devices WHERE id=?", (row["id"],)
                ).fetchone()
            device = row["id"] if self.valid_device(row, ctx, p, now) else ""
            if not device and (enroll or (strict and (p["devices"] or admin))):
                if (
                    row
                    and row["state"] == "pending"
                    and row["until"] > now
                    and row["ip"] == ctx["ip"]
                ):
                    return dict(
                        pending=True,
                        id=row["id"],
                        ip=row["ip"],
                        label=row["label"],
                        created=row["created"],
                    )
                if (
                    db.execute(
                        "SELECT count(*) FROM devices WHERE uid=? AND created>?",
                        (uid, now - 86400),
                    ).fetchone()[0]
                    >= p["requests"]
                ):
                    raise Denied("device_request_limit", 429)
                rid, challenge = secrets.token_hex(12), secrets.token_urlsafe(48)
                db.execute(
                    """INSERT INTO devices(id,uid,name,label,ip,created,until,last,state,proof)
                    VALUES(?,?,?,?,?,?,?,?,'pending',?)""",
                    (
                        rid,
                        uid,
                        name,
                        label(agent),
                        ctx["ip"],
                        now,
                        now + p["pending_minutes"] * 60,
                        now,
                        digest(challenge),
                    ),
                )
                self.log(db, ctx, "pending", name, rid)
                return dict(
                    pending=True,
                    id=rid,
                    ip=ctx["ip"],
                    label=label(agent),
                    created=now,
                    credential=challenge,
                    key=key,
                    age=p["pending_minutes"] * 60,
                )
            if strict:
                db.execute(
                    """DELETE FROM sessions WHERE id IN (SELECT id FROM sessions WHERE uid=?
                    ORDER BY created DESC LIMIT -1 OFFSET ?)""",
                    (uid, p["max_sessions"] - 1),
                )
            db.execute(
                "INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    sid,
                    uid,
                    name,
                    admin,
                    device,
                    ctx["ip"],
                    str(ctx["port"]),
                    now,
                    now,
                    now + ttl,
                    program,
                ),
            )
            self.log(db, ctx, "login" if device else "unbound_login", name, device)
            return dict(credential=credential, key=key, age=p["days"] * 86400)

    def validate(self, ctx, uid, admin, cookies, sid, bearer=False):
        from . import Denied

        now = time.time()
        with self.db() as db:
            p = self.check_user(db, ctx, uid, admin)
            strict = p["mode"] != "observe"
            if (
                not sid
                and not strict
                and not p.get("reject_legacy")
                and not p["reject_user_legacy"]
            ):
                return p
            s = db.execute(
                "SELECT * FROM sessions WHERE id=? AND uid=? AND until>?",
                (sid, uid, now),
            ).fetchone()
            if not s or s["admin"] != bool(admin):
                raise Denied("session_expired", 401)
            if strict and (bearer or s["program"]) and not p["program"]:
                raise Denied("program_disabled")
            if s["device"]:
                row = db.execute(
                    "SELECT * FROM devices WHERE uid=? AND id=?", (uid, s["device"])
                ).fetchone()
                if not self.valid_device(
                    row, ctx, p, now
                ) or not secrets.compare_digest(
                    row["proof"], digest(cookies.get(cookie(uid), ""))
                ):
                    raise Denied("device_invalid", 401)
            elif strict and (p["devices"] or admin):
                raise Denied("device_required", 401)
            ports = s["ports"].split(",")
            port = str(ctx["port"])
        if now - s["last"] >= 60 or port not in ports:
            with self.db(True) as db:
                db.execute(
                    """UPDATE sessions SET last=?, ports=CASE WHEN instr(','||ports||',',','||?||',')=0
                    THEN ports||','||? ELSE ports END WHERE id=?""",
                    (now, port, port, sid),
                )
                db.execute("UPDATE devices SET last=? WHERE id=?", (now, s["device"]))
        return p

    def revoke(self, sid):
        with self.db(True) as db:
            db.execute("DELETE FROM sessions WHERE id=?", (sid,))

    def decide(self, db, actor, rid, action, scope="", note=""):
        from . import Denied

        now = time.time()
        r = db.execute("SELECT * FROM devices WHERE id=?", (rid,)).fetchone()
        if not r:
            raise ValueError("device")
        if action in ("reject", "revoke"):
            db.execute(
                "UPDATE devices SET state=?,proof=NULL WHERE id=?", (action, rid)
            )
            db.execute("DELETE FROM sessions WHERE device=?", (rid,))
            return
        if (
            action not in ("approve", "temporary")
            or r["state"] != "pending"
            or r["until"] <= now
            or actor == r["uid"]
        ):
            raise Denied("approval_invalid")
        p = self.policy(db, r["uid"])
        if (
            db.execute(
                "SELECT count(*) FROM devices WHERE uid=? AND state IN ('active','approved') AND until>? AND last>?",
                (r["uid"], now, now - p["idle_days"] * 86400),
            ).fetchone()[0]
            >= p["max_devices"]
        ):
            raise Denied("device_limit")
        duration = (
            p["temp_hours"] * 3600 if action == "temporary" else p["days"] * 86400
        )
        db.execute(
            "UPDATE devices SET state='approved',until=?,scope=?,note=? WHERE id=?",
            (now + duration, scope, note, rid),
        )
