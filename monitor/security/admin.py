import json
import os
import time
from ipaddress import ip_network, ip_address
from aiohttp import web
from ..auth import read_accounts
from . import DEFAULTS, Denied
from .identity import digest
from . import api_keys, applications, enrollment, employee

GLOBAL = {
    *employee.GLOBAL_FIELDS,
    "mtls_proxies", "pause_api_submit", "strict_access", "pause_logins",
    "mode",
    "self_enroll",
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
        if key not in DEFAULTS or type(value) is not type(DEFAULTS[key]):
            raise ValueError("field")
        if not uid and key in ("disabled", "program", *employee.USER_FIELDS):
            raise ValueError("user-only policy")
        if key in ("mfa_attempts", "mfa_cooldown", "trust_days") and (
            value < 1
            or value > {"mfa_attempts": 10, "mfa_cooldown": 120, "trust_days": 90}[key]
        ):
            raise ValueError("range")
        if key == "mfa" and value not in ("all", "selected", "admins"):
            raise ValueError("mfa")
        if key == "mode" and value not in ("observe", "enforce", "emergency"):
            raise ValueError("mode")
        if key=="employee_inflight" and value>7:
            raise ValueError("range")
        if type(value) is int and not 1 <= value <= 100000:
            raise ValueError("range")
        if isinstance(value, list):
            for entry in value:
                if not isinstance(entry, str) or not entry or len(entry) > 200:
                    raise ValueError("entry")
                if key in ("allow", "deny", "proxies", "mtls_proxies"):
                    ip_network(entry)


def write_policy(db, uid, changes, version=None):
    validate(uid, changes)
    row = db.execute("SELECT * FROM policy WHERE uid=?", (uid,)).fetchone()
    current = row["version"] if row else 0
    if version is not None and version != current:
        raise Denied("policy_changed", 409)
    value = json.loads(row["body"]) if row else {}
    if "self_enroll" in changes and changes["self_enroll"] != value.get(
        "self_enroll", DEFAULTS["self_enroll"]
    ):
        db.execute("DELETE FROM challenges WHERE secret IS NOT NULL")
    if uid and (('employee_api' in changes and changes['employee_api'] != value.get('employee_api', False))
                or value.get('employee_api') and (changes.get('program') is False or changes.get('disabled'))):
        api_keys.revoke_all(db, uid)
    if changes.get('program') is False:
        db.execute("UPDATE api_requests SET state='cancelled' WHERE uid=? AND state='approved'", (uid,))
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
        changes = data.get("changes", {})
        result = {"ok": True}
        sensitive = op in ("employee_reset", "employee_revoke") or op in enrollment.ACTIONS or op in (api_keys.ACTIONS | applications.DECISIONS) or op in ("approve", "invite", "reset", "cancel_invite", "regenerate") or (
            op == "policy"
            and set(changes).intersection(
                {
                    "mtls_proxies", "pause_api_submit", "strict_access", "pause_logins", "allow", "deny", "max_devices",
                    "mfa",
                    "require_mfa",
                    "self_enroll",
                    *employee.USER_FIELDS, *employee.GLOBAL_FIELDS, "program",
                    "programmatic_api_enabled",
                    "proxies",
                    "trust_days",
                    "disabled", "mfa_attempts",
                    "mfa_cooldown",
                }
            )
        )
        if op == "policy":
            version = db.execute("SELECT version FROM policy WHERE uid=?", (uid,)).fetchone()
            if int(data["version"]) != (version[0] if version else 0):
                raise Denied("policy_changed", 409)
        if sensitive:
            if not store.verify(db, actor, data.get("otp", ""), ctx):
                return store.wrong(db, actor, ctx, store.policy(db, actor))
        if op in enrollment.ACTIONS:
            from ..editor_identity import enabled
            if accounts.get(actor, {}).get('admin') and enabled(accounts[actor].get('username')):
                ctx = dict(ctx, editor_review=actor)
            enrollment.decide(store, db, ctx, actor, key, op,
                              single_admin=enrollment.sole_admin(accounts, actor))
            return result
        if op in ('employee_reset','employee_revoke'):
            if not uid or not ctx.get('secure') or accounts[uid]['admin']:
                raise Denied('staff_account_required')
            employee.revoke(db, uid, reset=op=='employee_reset')
            api_keys.revoke_all(db, uid)
        elif op in (api_keys.ACTIONS | applications.DECISIONS):
            if not uid or not ctx.get("secure"):
                raise Denied("secure_account_required")
            if op in applications.DECISIONS:
                if not ctx.get('vault') and db.execute(
                    "SELECT 1 FROM api_requests WHERE id=? AND fingerprint=''", (key,)).fetchone():
                    raise Denied('secure_account_required')
                if accounts[uid]['admin'] or actor == uid:
                    raise Denied('staff_account_required')
                result.update(applications.decide(store, db, uid, data, vault=ctx.get('vault')))
            elif op == 'api_reveal':
                from .vault import reveal
                result.update(id=key, secret=reveal(db, ctx.get('vault'), uid, key))
            else:
                result.update(api_keys.manage(store, db, uid, data, vault=ctx.get('vault')))
        elif op in ("invite", "reset", "cancel_invite"):
            if not uid or accounts[uid]["admin"]:
                raise Denied("管理员绑定仅允许服务器控制台操作")
            if op == "cancel_invite":
                db.execute("DELETE FROM invites WHERE uid=?", (uid,))
                db.execute("DELETE FROM challenges WHERE uid=?", (uid,))
            else:
                result["invite"] = store.invite(db, uid, op == "reset")
        elif op == "regenerate":
            result["recovery"] = store.recovery_codes(db, actor)
        elif op == "clear_devices" and uid:
            store.clear_user(db, uid)
        elif op == "policy":
            if uid == actor and changes.get("disabled"):
                raise Denied("cannot_disable_self")
            if changes.get("strict_access") and not store.policy(db)["strict_access"]:
                if not ctx.get("secure") or not session["device"]:
                    raise Denied("https_required")
                db.execute("DELETE FROM sessions WHERE id!=?", (sid,))
                db.execute("DELETE FROM challenges")
                db.execute("DELETE FROM trusted")
                db.execute("UPDATE devices SET state='revoke',proof=NULL WHERE id!=?", (session["device"],))
            write_policy(db, uid, changes, int(data["version"]))
            store.check_user(db, ctx, actor, True)
            if changes.get("disabled"):
                api_keys.revoke_all(db, uid)
                store.clear_user(db, uid)
                enrollment.expire(db)
                for row in db.execute("""SELECT id,state FROM enrollments JOIN device_requests USING(id)
                                         WHERE uid=? AND state IN ('active','pending','approved')""", (uid,)).fetchall():
                    operation = 'passkey_reset' if row['state'] == 'active' else 'passkey_reject'
                    enrollment.decide(store, db, ctx, actor, row['id'], operation)
        elif op in ("revoke", "approve", "reject"):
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
            (uid+' '+','.join(f'{k}={changes[k]}' for k in sorted(changes) if k in (
                employee.USER_FIELDS | employee.GLOBAL_FIELDS | {'program','programmatic_api_enabled','pause_api_submit'})))
            if op=='policy' and (employee.USER_FIELDS | employee.GLOBAL_FIELDS | {'programmatic_api_enabled','pause_api_submit'}).intersection(changes) else
            (uid + " " + result.get("id", "")) if op in (api_keys.ACTIONS | applications.DECISIONS) else
            uid or key or ",".join(data.get("changes", {})),
        )
    return result


def report(store, accounts, ip="", query=""):
    now = time.time()
    with store.db() as db:

        def rows(sql, *args):
            return [dict(r) for r in db.execute(sql, args)]

        policies = {
            r["uid"]: dict(version=r["version"], body=json.loads(r["body"]))
            for r in db.execute("SELECT * FROM policy")
        }
        events = rows("""SELECT * FROM events WHERE (?='' OR ip=?)
                       AND (?='' OR instr(name,?) OR instr(detail,?)) ORDER BY at DESC LIMIT 500""",
                      ip, ip, query, query, query)
        devices = rows(
            """SELECT d.id,d.uid,d.name,d.label,d.ip,d.created,d.until,d.last,d.state,d.scope,d.note,
                      coalesce(i.first_ip,d.ip) AS first_ip,coalesce(i.trust_start,d.created) AS trust_start,
                      t.until AS trusted_until
               FROM devices d LEFT JOIN device_info i ON i.device=d.id
               LEFT JOIN trusted t ON t.device=d.id ORDER BY d.last DESC LIMIT 1000"""
        )
        active = set()
        for d in devices:
            uid = d["uid"]
            policy = {**DEFAULTS, **policies.get("", {}).get("body", {}),
                      **policies.get(uid, {}).get("body", {})}
            if d["state"] == "pending" and d["until"] <= now:
                d["state"] = "expired"
            if d["state"] == "active":
                if min(d["until"], d["last"] + policy["idle_days"] * 86400) <= now:
                    d["state"] = "expired"
                else:
                    active.add(d["id"])
            trust_end = min(d["trusted_until"] or 0, d.pop("trust_start") + policy["trust_days"] * 86400)
            if d["id"] not in active or accounts.get(uid, {}).get("admin") or not policy["devices"] or trust_end <= now:
                trust_end = None
            d["trusted_until"] = trust_end
        sessions = rows(
            """SELECT s.*,d.label FROM sessions s JOIN authenticated a ON a.sid=s.id
               LEFT JOIN devices d ON d.id=s.device AND d.uid=s.uid
               WHERE s.until>? AND (s.device='' OR (d.state='active' AND d.until>?))
               ORDER BY s.last DESC LIMIT 1000""", now, now
        )
        return dict(
            server_time=now,
            employee_grants=employee.report(db),
            api_requests=[{**dict(r), 'scopes': json.loads(r['scopes'])} for r in db.execute(
                """SELECT id,uid,ip,port,label,scopes,created,until,state,fingerprint,expires,key_id,
                   substr(browser,-8) AS browser_id,
                   (SELECT d.label FROM devices d WHERE d.id=api_requests.browser AND d.uid=api_requests.uid) AS platform
                   FROM api_requests
                   WHERE state='claimed' OR until>? ORDER BY (state='pending') DESC,created DESC""", (now,))],
            api_devices=rows("SELECT * FROM api_devices ORDER BY created DESC"),
            api_keys=[{**dict(r), **{k: json.loads(r[k]) for k in ("ports", "networks", "scopes")}}
                      for r in db.execute("SELECT id,uid,device,label,ports,networks,scopes,created,issued,expires,last,state, EXISTS(SELECT 1 FROM api_vault v WHERE v.id=api_keys.id) AS managed FROM api_keys ORDER BY created DESC")],
            factors=rows(
                """SELECT uid,bound,verified,(SELECT count(*) FROM recovery r WHERE r.uid=f.uid) AS remaining FROM factors f"""
            ),
            invitations=rows(
                "SELECT uid,expires FROM invites WHERE expires>? AND failures<5", now
            ),
            routes=rows("SELECT * FROM routes ORDER BY category,route,port"),
            defaults=DEFAULTS,
            policies=policies,
            accounts=accounts,
            events=events,
            devices=devices,
            sessions=sessions,
            bans=rows("SELECT * FROM bans WHERE until>?", now),
            counts=rows(
                "SELECT kind,count(*) AS n FROM events WHERE at>? GROUP BY kind",
                now - 86400,
            ),
        )


def staff_review(request, cfg):
    return (cfg is None and os.environ.get('AM_DEVICE_REVIEW') == '114'
            and request.secure and request.host == '172.16.4.114:8191'
            and request['security']['port'] == 8191)


def employee_accounts(path):
    return {uid:dict(username=row['username'],admin=bool(row.get('admin')),
                     disabled=bool(row.get('disabled')),staff=row.get('passkey_only') is True)
            for uid,row in read_accounts(path,True).items()}


async def center(request):
    from ..api import STATE, ADMIN, session_cookie
    from ..ingress import current

    state = request.app[STATE]
    cfg = current()
    direct = staff_review(request, cfg)
    can_review = direct or cfg and cfg.passkeys and request['security']['port'] in (8191, cfg.admin)
    accounts = await state.work(employee_accounts if direct else read_accounts, state.config.users)
    if request.method == "POST":
        data = await request.json()
        if not isinstance(data, dict) or not data.get("action"):
            raise ValueError("action")
        if direct and data['action'] in ('api_approve_request','api_create','api_reveal','api_rotate','api_edit','api_resume','api_device'):
            raise Denied('issuance_disabled')
        if not direct and (data['action'] in ('employee_reset','employee_revoke') or
                           data['action']=='policy' and (employee.USER_FIELDS | employee.GLOBAL_FIELDS).intersection(data.get('changes', {}))):
            raise Denied('staff_account_required')
        if data['action'] == 'policy' and data.get('changes', {}).get('employee_api'):
            target=accounts.get(data.get('uid'), {})
            if not direct or target.get('admin', True) or not target.get('staff') or target.get('disabled'):
                raise Denied('staff_account_required')
        if current() and data['action'] in ('api_approve_request', 'api_create', 'api_reveal', 'api_rotate'):
            raise Denied('issuance_disabled')
        if data['action'] in enrollment.ACTIONS:
            if not can_review:
                raise Denied('passkey_review_disabled')
            request['security']['inventory'] = {} if direct else cfg.devices
            request['security']['device_registration'] = direct or cfg.device_registration
        result = await state.work(
            action,
            state.security,
            accounts,
            dict(request["security"], vault=getattr(state, 'vault', None) if request.secure else None),
            request[ADMIN]["id"],
            digest(request.cookies[session_cookie(request)]),
            data,
        )
    else:
        result = await state.work(
            report, state.security, accounts, request.query.get("ip", ""), request.query.get("q", "")[:128]
        )
        if can_review:
            result['single_admin'] = enrollment.sole_admin(accounts, request[ADMIN]['id'])
            result['enrollments'] = await state.work(enrollment.listing, state.security)
        result['employee_pool'] = direct
        if direct and hasattr(state, 'store'):
            from .. import employee_jobs, local_policy
            if getattr(state,'policy_socket',None):
                try:
                    result['employee_resource'] = await local_policy.call(state.policy_socket,'employee_policy',{})
                except web.HTTPException:
                    result['employee_resource'] = None
            def latest():
                with closing(state.store.connect()) as db:
                    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='employee_jobs'").fetchone():
                        return [],{}
                return employee_jobs.find(state.store.path),employee_jobs.totals(state.store.path)
            from contextlib import closing
            result['employee_jobs'],result['employee_totals'] = await state.work(latest)
        result['issuance_disabled'] = direct or bool(current())
        result['managed_gateway'] = bool(getattr(state, 'vault', None))
    return web.json_response(result, status=result.pop("status", 200), headers={"Cache-Control": "no-store"})
