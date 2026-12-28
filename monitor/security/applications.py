"""Web-only application, administrator decision, then atomic one-time issuance."""
import asyncio
import json
import secrets
import time

from aiohttp import web

from . import Denied, api_keys
from .source import address, matches


def lan_application(request):
    ctx = request['security']
    host = '172.16.4.220'
    local = request.transport.get_extra_info('sockname')
    return (ctx['port'] in range(8180, 8188) and str(address(local[0])) == host
            and request.headers.getall('Host', []) == [f"{host}:{ctx['port']}"]
            and ctx['peer'] == ctx['ip'] and matches(ctx['peer'], ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')))


DECISIONS = {'api_approve_request', 'api_reject_request'}
OPEN = ('pending', 'approved')


def decide(store, db, uid, data):
    from .admin import write_policy

    now = time.time()
    row = db.execute('SELECT * FROM api_requests WHERE uid=? AND id=? AND until>?',
                     (uid, data['id'], now)).fetchone()
    if not row or row['state'] not in OPEN:
        raise Denied('request_unavailable', 409)
    if data['action'] == 'api_reject_request':
        db.execute("UPDATE api_requests SET state='rejected' WHERE id=?", (row['id'],))
        return {'id': row['id']}
    if row['state'] != 'pending':
        raise Denied('request_unavailable', 409)
    ctx = {'ip': row['ip']}
    policy = store.check_user(db, ctx, uid, False)
    browser = db.execute('SELECT * FROM devices WHERE uid=? AND id=?', (uid, row['browser'])).fetchone()
    if not store.valid_device(browser, ctx, policy, now) or browser['ip'] != row['ip']:
        raise Denied('device_invalid')
    scopes = data['scopes']
    api_keys.permissions(dict(scopes=scopes, ports=[row['port']], networks=[row['ip']], expires=data.get('expires')))
    if not set(scopes) <= set(json.loads(row['scopes'])):
        raise Denied('api_scope_denied')
    if not policy['program']:
        if db.execute("SELECT 1 FROM api_keys WHERE uid=? AND state!='revoked'", (uid,)).fetchone():
            raise Denied('existing_keys_suspended', 409)
        write_policy(db, uid, {'program': True})
    if row['fingerprint']:
        existing = db.execute('SELECT uid,id FROM api_devices WHERE fingerprint=? AND revoked IS NULL',
                              (row['fingerprint'],)).fetchone()
    else:
        # HTTP establishes browser identity only. The approver must select a registered certificate.
        existing = db.execute('SELECT uid,id FROM api_devices WHERE uid=? AND id=? AND revoked IS NULL',
                              (uid, data.get('device'))).fetchone()
        if not existing:
            raise Denied('device_invalid')
    if existing and existing['uid'] != uid:
        raise Denied('certificate_already_registered', 409)
    device = existing['id'] if existing else api_keys.manage(store, db, uid, dict(
        action='api_device', label=row['label'], fingerprint=row['fingerprint']))['id']
    db.execute("UPDATE api_requests SET state='approved',device=?,scopes=?,expires=?,until=? WHERE id=?",
               (device, json.dumps(scopes), data.get('expires'), now + 86400, row['id']))
    return {'id': row['id']}


def process(store, uid, sid, ctx, fingerprint, data):
    op = data['action']
    now = time.time()
    with store.db(op != 'status') as db:
        policy = store.check_user(db, ctx, uid, False)
        session = db.execute('''SELECT s.device,s.name,a.stamp FROM sessions s JOIN authenticated a ON a.sid=s.id
                                JOIN devices d ON d.id=s.device AND d.uid=s.uid AND d.state='active'
                                WHERE s.id=? AND s.uid=? AND s.admin=0 AND s.until>? AND s.ip=? AND d.ip=?''',
                             (sid, uid, now, ctx['ip'], ctx['ip'])).fetchone()
        if not session:
            raise Denied('staff_browser_required')
        if not ctx['secure']:
            if fingerprint or op not in ('status', 'apply', 'cancel'):
                raise Denied('https_required')
        elif not fingerprint:
            raise Denied('client_certificate_required')
        if ctx['port'] not in range(8180, 8188):
            raise Denied('api_port_denied')
        binding = (uid, session['device'], session['stamp'], fingerprint, ctx['ip'], ctx['port'])
        row = db.execute('''SELECT * FROM api_requests WHERE uid=? AND browser=? AND stamp=?
                            AND (fingerprint=? OR (fingerprint='' AND device IN
                                (SELECT id FROM api_devices WHERE fingerprint=? AND uid=? AND revoked IS NULL)))
                            AND ip=? AND port=? ORDER BY created DESC LIMIT 1''',
                         (*binding[:4], fingerprint, uid, *binding[4:])).fetchone()
        state = row['state'] if row else 'none'
        if state in OPEN and row['until'] <= now:
            state = 'expired'
        if op == 'status':
            return dict(state=state, name=session['name'], ip=ctx['ip'], port=ctx['port'],
                        certificate=fingerprint[-12:], enabled=policy['programmatic_api_enabled'],
                        key_id=row['key_id'] if row else '', id=row['id'] if row else '', label=row['label'] if row else '',
                        until=row['until'] if row else None, scopes=json.loads(row['scopes']) if row else [],
                        expires=row['expires'] if row else None)
        if op == 'apply':
            if state in OPEN:
                raise Denied('request_exists', 409)
            if db.execute("SELECT count(*) FROM api_requests WHERE uid=? AND state IN ('pending','approved') AND until>?",
                          (uid, now)).fetchone()[0] >= 5:
                raise Denied('request_limit', 429)
            label = api_keys.label(data)
            scopes = data['scopes']
            api_keys.permissions(dict(scopes=scopes, ports=[ctx['port']], networks=[ctx['ip']]))
            if not store.verify(db, uid, data['otp'], ctx):
                return store.wrong(db, uid, ctx, policy)
            rid = secrets.token_hex(16)
            db.execute("DELETE FROM api_requests WHERE state!='claimed' AND until<?", (now - 30*86400,))
            db.execute('''INSERT INTO api_requests(id,uid,browser,stamp,fingerprint,ip,port,label,scopes,created,until,state,key_id)
                          VALUES(?,?,?,?,?,?,?,?,?,?,?,'pending',?)''',
                       (rid, *binding, label, json.dumps(sorted(set(scopes))), now, now + 86400, secrets.token_hex(12)))
            store.log(db, ctx, 'api_request', session['name'], rid)
            return {'id': rid}
        if state not in OPEN or row['id'] != data['id']:
            raise Denied('request_unavailable', 409)
        if op == 'cancel':
            db.execute("UPDATE api_requests SET state='cancelled' WHERE id=?", (row['id'],))
            store.log(db, ctx, 'api_request_cancel', session['name'], row['id'])
            return {'ok': True}
        if state != 'approved' or not policy['program']:
            raise Denied('request_unavailable', 409)
        if row['expires'] and row['expires'] <= now:
            raise Denied('api_expired')
        if not store.verify(db, uid, data['otp'], ctx):
            return store.wrong(db, uid, ctx, policy)
        result = api_keys.manage(store, db, uid, dict(action='api_create', label=row['label'], device=row['device'],
                                 networks=[row['ip']], ports=[row['port']], scopes=json.loads(row['scopes']),
                                 expires=row['expires']), reserved_id=row['key_id'])
        db.execute("UPDATE api_requests SET state='claimed' WHERE id=?", (row['id'],))
        store.log(db, ctx, 'api_request_claim', session['name'], row['id']+' '+result['id'])
        return result


def endpoint(store):
    async def handle(request):
        ctx = request['security']
        if request.get('am_internal_transport') or (not ctx['secure'] and not lan_application(request)):
            raise Denied('https_required')
        if not request.get('am_browser_sid') or 'Authorization' in request.headers:
            raise Denied('staff_browser_required')
        if request.method == 'GET':
            data = {'action': 'status'}
        else:
            scheme = 'https://' if ctx['secure'] else 'http://'
            if request.headers.getall('Origin', []) != [scheme + request.host]:
                raise Denied('invalid_origin')
            if request.content_type != 'application/json' or not 0 < (request.content_length or 0) <= 2048:
                raise Denied('invalid_application', 400)
            try:
                data = await request.json()
                fields = {'apply': {'label', 'scopes', 'otp'}, 'claim': {'id', 'otp'}, 'cancel': {'id'}}[data['action']]
                if set(data) != fields | {'action'} or any(not isinstance(data[k], str) for k in fields - {'scopes'}):
                    raise ValueError
            except (KeyError, TypeError, ValueError):
                raise Denied('invalid_application', 400)
        fingerprint = api_keys.certificate(request, request['am_mtls_proxies']) if ctx['secure'] else ''
        try:
            result = await asyncio.to_thread(process, store, request['user_id'], request['am_browser_sid'],
                                             ctx, fingerprint, data)
        except (TypeError, ValueError):
            raise Denied('invalid_application', 400)
        return web.json_response(result, status=result.pop('status', 200), headers={'Cache-Control': 'no-store'})
    return handle
