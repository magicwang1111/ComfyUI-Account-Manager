import hashlib
import secrets
import time

from .source import matches

SCHEMA = """
CREATE TABLE IF NOT EXISTS devices(id TEXT PRIMARY KEY,uid TEXT,name TEXT,label TEXT,ip TEXT,
    created REAL,until REAL,last REAL,state TEXT,proof TEXT,scope TEXT DEFAULT '',note TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS device_owner ON devices(uid,created);
CREATE TABLE IF NOT EXISTS device_info(device TEXT PRIMARY KEY,first_ip TEXT,trust_start REAL);
CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY,uid TEXT,name TEXT,admin INTEGER,device TEXT,
    ip TEXT,ports TEXT,created REAL,last REAL,until REAL,program INTEGER);
CREATE INDEX IF NOT EXISTS session_device ON sessions(device);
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
    if browser == "Edg":
        browser = "Edge"
    return f"{os} / {browser}"


class Identity:
    def reset_monitor_sessions(self, port):
        # Monitor sessions depend on this process's in-memory Auth. Web JWTs survive.
        with self.db(True) as db:
            db.execute("DELETE FROM authenticated WHERE sid IN (SELECT id FROM sessions WHERE admin=1 AND ports=?)", (str(port),))
            db.execute("DELETE FROM sessions WHERE admin=1 AND ports=?", (str(port),))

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
        record,
        cookies,
        agent,
        sid,
        ttl,
        purpose,
        token="",
        code="",
        remember=False,
        *, device_users=None,
    ):
        from . import Denied
        from .mfa import required, stamp

        now = time.time()
        admin = bool(record.get("admin"))
        name = record["username"]
        if purpose == "monitor" and not admin:
            raise Denied("administrator_required")
        key = ctx.get('device_prefix','') + cookie(uid)
        with self.db(True) as db:
            p = self.check_user(db, ctx, uid, admin)
            if db.execute(
                "SELECT 1 FROM bans WHERE ip=? AND until>?", (ctx["ip"], now)
            ).fetchone():
                raise Denied("login_cooldown", 429)
            if p["pause_logins"] and purpose != "monitor":
                raise Denied("logins_paused")
            old = db.execute(
                "SELECT stamp FROM authenticated JOIN sessions ON sessions.id=authenticated.sid WHERE sessions.uid=? AND stamp!=? LIMIT 1",
                (uid, stamp(record)),
            ).fetchone()
            if old:
                self.clear_user(db, uid)
            row = db.execute(
                "SELECT d.*,t.stamp,t.until AS trusted_until,coalesce(i.trust_start,d.created) AS trust_start FROM devices d LEFT JOIN trusted t ON t.device=d.id LEFT JOIN device_info i ON i.device=d.id WHERE d.uid=? AND d.proof=?",
                (uid, digest(cookies.get(key, ""))),
            ).fetchone()
            valid = self.valid_device(row, ctx, p, now)
            known = (
                valid
                and not admin
                and p["devices"]
                and row["stamp"] == stamp(record)
                and min(row["trusted_until"], row["trust_start"] + p["trust_days"] * 86400)
                > now
                and row["ip"] == ctx["ip"]
            )
            factor = db.execute(
                "SELECT secret FROM factors WHERE uid=?", (uid,)
            ).fetchone()
            needs = required(p, admin) or bool(factor)
            managed = ctx.get('registered_device')
            if managed:
                from .enrollment import issued, original_factor, previous_reset
                enrollment = issued(db, ctx['certificate'])
                if (admin or record.get('disabled') or not record.get('passkey_only') or device_users is None
                        or enrollment['uid'] != uid or enrollment['username'] != name
                        or purpose != f"device:{enrollment['id']}:{ctx['origin']}"):
                    raise Denied('device_unapproved')
                if enrollment['state'] == 'approved':
                    reset = previous_reset(db, uid)
                    if reset:
                        original_factor(db, uid, reset)
                known, needs, remember = False, True, False
            elif record.get('passkey_only') or ctx.get('certificate'):
                enrollment = db.execute("""SELECT id FROM enrollments WHERE uid=? AND cert=?
                    AND state='active'""",(uid,ctx.get('certificate'))).fetchone()
                if (not enrollment or not record.get('passkey_only') or admin or record.get('disabled')
                        or purpose != f"passkey:{enrollment[0]}:{ctx.get('origin')}"):
                    raise Denied('passkey_required')
                known, needs, remember = False, True, False

            result = {}
            if purpose == "renew":
                known = False
                needs = True
            if token or (needs and not known):
                editor = uid.startswith('editor:')
                if editor:
                    from ..editor_identity import challenge
                    if not managed:
                        raise Denied('device_unapproved')
                    result = challenge(self, db, ctx, uid, record, purpose, p, token, code, enrollment)
                else:
                    result = self.challenge(db, ctx, uid, record, purpose, p, token, code)
                if "stage" in result or "error" in result:
                    return result
                if managed and enrollment['state'] == 'approved':
                    try:
                        if not editor:
                            device_users.add_passkey_user(uid, name, version=record['token_version'])
                    except (KeyError, ValueError):
                        raise Denied('account_changed', 409) from None
                    db.execute("UPDATE enrollments SET state='active',until=NULL WHERE id=?", (enrollment['id'],))
                    self.log(db, ctx, 'device_activated', name, enrollment['id'])
                if result.get("recovery") and purpose != "renew":
                    valid = False
            # Registration identifies the browser. Only a separate trust grant
            # can skip MFA, and that grant never applies to administrators.
            device = row["id"] if valid else secrets.token_hex(12)
            credential = cookies[key] if valid else secrets.token_urlsafe(48)
            age = max(90 * 86400, int(ttl))
            # Only the dedicated employee endpoint can use managed certificate
            # approval in place of a second browser review. MFA was required above.
            reviewed = managed and ctx.get('device_review_only') and not admin
            if p["strict_access"] and not valid and not reviewed:
                if row and row["state"] == "pending" and row["until"] > now and row["ip"] == ctx["ip"]:
                    device, credential = row["id"], cookies[key]
                else:
                    db.execute("UPDATE devices SET state='expired',proof=NULL WHERE state='pending' AND until<=?", (now,))
                    db.execute("INSERT INTO devices VALUES(?,?,?,?,?,?,?,?,'pending',?,'','')",
                               (device, uid, name, label(agent), ctx["ip"], now, now+86400, now, digest(credential)))
                    self.log(db, ctx, "device_requested", name, device)
                return dict(result, stage="pending", device=device, key=key, credential=credential, age=age)
            if not admin and (reviewed or not p["strict_access"]):
                others = db.execute(
                    "SELECT id FROM devices WHERE uid=? AND id!=? AND state='active' ORDER BY last DESC",
                    (uid, device),
                ).fetchall()
                for previous in others[p["max_devices"] - 1:]:
                    self.decide(db, "system", previous[0], "revoke")
                    self.log(db, ctx, "device_replaced", name, previous[0])
            if valid:
                if row["ip"] != ctx["ip"] or (not admin and not known):
                    credential = secrets.token_urlsafe(48)
                    db.execute("DELETE FROM sessions WHERE device=?", (device,))
                db.execute(
                    "UPDATE devices SET label=?,ip=?,last=?,until=?,proof=? WHERE id=?",
                    (label(agent), ctx["ip"], now, now + age, digest(credential), device),
                )
            else:
                db.execute(
                    "INSERT INTO devices VALUES(?,?,?,?,?,?,?,?,'active',?,'','')",
                    (device, uid, name, label(agent), ctx["ip"], now, now + age, now, digest(credential)),
                )
                self.log(db, ctx, "device_registered", name, device)
            db.execute(
                "INSERT OR IGNORE INTO device_info VALUES(?,?,?)",
                (device, row["ip"] if valid else ctx["ip"], row["created"] if valid else now),
            )
            if not known:
                db.execute("DELETE FROM trusted WHERE device=?", (device,))
                if needs and remember and not admin and p["devices"]:
                    db.execute("UPDATE device_info SET trust_start=? WHERE device=?", (now, device))
                    db.execute(
                        "INSERT INTO trusted VALUES(?,?,?)",
                        (device, stamp(record), now + p["trust_days"] * 86400),
                    )
                    self.log(db, ctx, "device_remembered", name, device)
            if purpose == "monitor":
                db.execute("DELETE FROM sessions WHERE device=? AND ports=?", (device, str(ctx["port"])))
            if not admin:
                db.execute(
                    "DELETE FROM sessions WHERE id IN (SELECT id FROM sessions WHERE uid=? ORDER BY created DESC LIMIT -1 OFFSET ?)",
                    (uid, p["max_sessions"] - 1),
                )
            db.execute(
                "INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?,?,?,0)",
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
                ),
            )
            db.execute(
                "INSERT INTO authenticated VALUES(?,?,?)", (sid, stamp(record), needs)
            )
            if record.get('passkey_only'):
                db.execute('UPDATE enrollments SET last=? WHERE id=?', (now,enrollment['id']))
            self.log(db, ctx, "login", name, device)
            return dict(
                result, credential=credential, key=key, age=age
            )

    def validate(self, ctx, uid, admin, cookies, sid, bearer=False, record=None):
        from . import Denied
        from .mfa import stamp, required

        now = time.time()
        with self.db() as db:
            p = self.check_user(db, ctx, uid, admin)
            s = db.execute(
                "SELECT s.*,a.stamp,a.mfa FROM sessions s JOIN authenticated a ON a.sid=s.id WHERE s.id=? AND s.uid=? AND s.until>?",
                (sid, uid, now),
            ).fetchone()
            if (
                not s
                or s["admin"] != bool(admin)
                or not record
                or s["stamp"] != stamp(record)
                or (required(p, admin) and not s["mfa"])
            ):
                raise Denied("session_expired", 401)
            if uid.startswith('editor:'):
                if not ctx.get('registered_device') or ctx.get('port') != 443 or admin:
                    raise Denied('device_invalid', 401)
                self.check_user(db, ctx, uid[7:], False)
            if ctx.get('registered_device'):
                from .enrollment import issued
                if issued(db, ctx['certificate'])['state'] != 'active':
                    raise Denied('device_invalid', 401)
            if record.get('passkey_only') or ctx.get('certificate'):
                if (not record.get('passkey_only') or not s['mfa'] or record.get('disabled')
                        or not db.execute("SELECT 1 FROM enrollments WHERE uid=? AND cert=? AND state='active'",
                                          (uid,ctx.get('certificate'))).fetchone()):
                    raise Denied('device_invalid',401)
            if bearer:
                raise Denied("PROGRAMMATIC_API_DISABLED")
            if (p["bind_ip"] or admin or s["mfa"]) and s["ip"] != ctx["ip"]:
                raise Denied("ip_changed", 401)
            if s["device"]:
                row = db.execute(
                    "SELECT * FROM devices WHERE uid=? AND id=?", (uid, s["device"])
                ).fetchone()
                if (
                    not self.valid_device(row, ctx, p, now)
                    or row["ip"] != ctx["ip"]
                    or not secrets.compare_digest(
                        row["proof"], digest(cookies.get(ctx.get('device_prefix','') + cookie(uid), ''))
                    )
                ):
                    raise Denied("device_invalid", 401)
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

        r = db.execute("SELECT * FROM devices WHERE id=?", (rid,)).fetchone()
        if not r:
            raise ValueError("device")
        if action == "approve":
            now = time.time()
            if r["state"] != "pending" or r["until"] <= now:
                raise Denied("device_request_expired")
            p = self.policy(db, r["uid"])
            count = db.execute("SELECT count(*) FROM devices WHERE uid=? AND state='active' AND until>? AND last>?",
                               (r["uid"], now, now-p["idle_days"]*86400)).fetchone()[0]
            if count >= p["max_devices"]:
                raise Denied("请先撤销旧设备或提高设备上限", 409)
            db.execute("UPDATE devices SET state='active',last=?,until=?,scope=?,note=? WHERE id=?",
                       (now, now+90*86400, scope, note, rid))
            return
        if action in ("reject", "revoke"):
            db.execute(
                "UPDATE devices SET state=?,proof=NULL WHERE id=?", (action, rid)
            )
            db.execute("DELETE FROM trusted WHERE device=?", (rid,))
            db.execute("DELETE FROM sessions WHERE device=?", (rid,))
            return
        raise Denied("unknown_device_action")
