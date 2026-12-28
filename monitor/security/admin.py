import json
import time
from ipaddress import ip_network, ip_address
from aiohttp import web
from ..auth import read_accounts
from . import DEFAULTS, Denied
from .identity import digest

GLOBAL = {
    "mode",
    "proxies",
    "programmatic_api_enabled",
    "mfa",
    "retention",
    "reject_legacy",
    "routes",
}


def validate(uid, changes):
    if not isinstance(changes, dict) or (uid and GLOBAL.intersection(changes)):
        raise ValueError("scope")
    for key, value in changes.items():
        if key not in DEFAULTS or type(value) != type(DEFAULTS[key]):
            raise ValueError("field")
        if key == "mode" and value not in ("observe", "enforce", "emergency"):
            raise ValueError("mode")
        if type(value) == int and not 1 <= value <= 100000:
            raise ValueError("range")
        if isinstance(value, list):
            for entry in value:
                if not isinstance(entry, str) or not entry or len(entry) > 200:
                    raise ValueError("entry")
                if key in ("allow", "deny", "proxies"):
                    ip_network(entry)


def write_policy(db, uid, changes, version=None):
    validate(uid, changes)
    row = db.execute("SELECT * FROM policy WHERE uid=?", (uid,)).fetchone()
    current = row["version"] if row else 0
    if version is not None and version != current:
        raise Denied("policy_changed", 409)
    value = json.loads(row["body"]) if row else {}
    value.update(changes)
    db.execute(
        "INSERT OR REPLACE INTO policy VALUES(?,?,?)",
        (uid, json.dumps(value), current + 1),
    )


def action(store, accounts, ctx, actor, sid, data):
    now = time.time()
    op = data["action"]
    uid = data.get("uid", "")
    key = data.get("id", "")
    if uid and uid not in accounts:
        raise ValueError("unknown user")
    with store.db(True) as db:
        session = db.execute(
            "SELECT * FROM sessions WHERE id=? AND uid=? AND admin=1 AND until>?",
            (sid, actor, now),
        ).fetchone()
        if not session:
            raise Denied("session_expired", 401)
        if op == "policy":
            changes = data["changes"]
            if (
                changes.get("mode") in ("emergency", "enforce")
                and not session["device"]
            ):
                raise Denied("请先授权当前管理员设备并重新登录")
            if uid == actor and changes.get("disabled"):
                raise Denied("cannot_disable_self")
            write_policy(db, uid, changes, int(data["version"]))
            store.check_user(db, ctx, actor, True)
            if changes.get("disabled"):
                db.execute("DELETE FROM sessions WHERE uid=?", (uid,))
        elif op in ("approve", "temporary", "reject", "revoke"):
            scope = data.get("scope", "").strip()
            for rule in scope.split():
                ip_network(rule)
            store.decide(db, actor, key, op, scope, data.get("note", "")[:100])
        elif op == "logout":
            db.execute("DELETE FROM sessions WHERE id=?", (key,))
        elif op == "logout_device":
            db.execute("DELETE FROM sessions WHERE device=? AND device!=?", (key, ""))
        elif op == "logout_user" and uid:
            write_policy(db, uid, {"reject_user_legacy": True})
            db.execute("DELETE FROM sessions WHERE uid=?", (uid,))
        elif op in ("logout_all", "logout_staff"):
            write_policy(db, "", {"reject_legacy": True})
            db.execute(
                "DELETE FROM sessions"
                if op == "logout_all"
                else "DELETE FROM sessions WHERE admin=0"
            )
        elif op in ("ban", "unban", "logout_ip"):
            ip = str(ip_address(key))
            if op == "ban":
                db.execute("INSERT OR REPLACE INTO bans VALUES(?,?)", (ip, now + 1800))
            elif op == "unban":
                db.execute("DELETE FROM bans WHERE ip=?", (ip,))
            else:
                db.execute("DELETE FROM sessions WHERE ip=?", (ip,))
        else:
            raise ValueError("action")
        store.log(
            db,
            ctx,
            "admin_" + op,
            actor,
            uid or key or ",".join(data.get("changes", {})),
        )
    return {"ok": True}


def report(store, accounts, ip=""):
    now = time.time()
    with store.db() as db:

        def rows(sql, *args):
            return [dict(r) for r in db.execute(sql, args)]

        policies = {
            r["uid"]: dict(version=r["version"], body=json.loads(r["body"]))
            for r in db.execute("SELECT * FROM policy")
        }
        events = (
            rows("SELECT * FROM events WHERE ip=? ORDER BY at DESC LIMIT 500", ip)
            if ip
            else rows("SELECT * FROM events ORDER BY at DESC LIMIT 500")
        )
        return dict(
            defaults=DEFAULTS,
            policies=policies,
            accounts=accounts,
            events=events,
            devices=rows(
                "SELECT id,uid,name,label,ip,created,until,last,state,scope,note FROM devices ORDER BY created DESC LIMIT 1000"
            ),
            sessions=rows(
                "SELECT * FROM sessions WHERE until>? ORDER BY last DESC LIMIT 1000",
                now,
            ),
            bans=rows("SELECT * FROM bans WHERE until>?", now),
            counts=rows(
                "SELECT kind,count(*) AS n FROM events WHERE at>? GROUP BY kind",
                now - 86400,
            ),
        )


async def center(request):
    from ..api import STATE, ADMIN, COOKIE

    state = request.app[STATE]
    accounts = await state.work(read_accounts, state.config.users)
    if request.method == "POST":
        data = await request.json()
        if not isinstance(data, dict) or not data.get("action"):
            raise ValueError("action")
        result = await state.work(
            action,
            state.security,
            accounts,
            request["security"],
            request[ADMIN]["id"],
            digest(request.cookies[COOKIE]),
            data,
        )
    else:
        result = await state.work(
            report, state.security, accounts, request.query.get("ip", "")
        )
    return web.json_response(result)
