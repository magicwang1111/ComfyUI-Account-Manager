"""114 only. A browser can arm an installation, but never receives its bearer."""
import os
import re
import secrets
import time

from cryptography.fernet import InvalidToken

from . import Denied, enrollment
from .api_keys import issue_token
from .identity import digest
from .source import address

SCHEMA = '''
CREATE TABLE IF NOT EXISTS employee_grants(
 id TEXT PRIMARY KEY, uid TEXT NOT NULL, registration TEXT NOT NULL, ip TEXT NOT NULL,
 issued REAL NOT NULL, proof TEXT, pickup BLOB, last REAL, revoked REAL);
CREATE UNIQUE INDEX IF NOT EXISTS one_employee_grant ON employee_grants(uid) WHERE revoked IS NULL;
CREATE TABLE IF NOT EXISTS employee_binding(uid TEXT PRIMARY KEY, registration TEXT, ip TEXT);
CREATE TRIGGER IF NOT EXISTS close_employee_grants AFTER UPDATE OF state ON enrollments
 WHEN NEW.state!='active' BEGIN
 UPDATE employee_grants SET revoked=unixepoch(),proof=NULL,pickup=NULL
 WHERE registration=NEW.id AND revoked IS NULL;
END;
CREATE TRIGGER IF NOT EXISTS replace_employee_cert AFTER UPDATE OF cert ON enrollments
 WHEN OLD.cert IS NOT NEW.cert BEGIN
 UPDATE employee_grants SET revoked=unixepoch(),proof=NULL,pickup=NULL
 WHERE registration=NEW.id AND revoked IS NULL;
END;
'''
PICKUP_SECONDS = 2 * 60 * 60
USER_FIELDS = {'employee_api', 'employee_pause'}
GLOBAL_FIELDS = {'employee_submit', 'employee_inflight', 'maintenance_pause'}


def revoke(db, uid, reset=False):
    db.execute('UPDATE employee_grants SET proof=NULL,pickup=NULL,revoked=? WHERE uid=? AND revoked IS NULL',
               (time.time(), uid))
    if reset:
        db.execute('DELETE FROM employee_binding WHERE uid=?', (uid,))


def verified(fingerprint):
    # Provisioned out of band by managed-device inventory, never from a CSR or device name.
    return bool(fingerprint and re.fullmatch('[0-9a-f]{64}', fingerprint) and
                fingerprint in os.environ.get('AM114_VERIFIED_DEVICE_CERTS', '').split())


def require_proof(db, ctx, uid):
    if not verified(ctx['certificate']):
        raise Denied('api_device_unverified')
    if not db.execute('SELECT 1 FROM factors WHERE uid=? AND secret IS NOT NULL', (uid,)).fetchone():
        raise Denied('mfa_required')


def device(auth, db, ctx):
    if not ctx.get('secure') or ctx.get('trusted') or ctx.get('port') != 443 or not ctx.get('certificate'):
        raise Denied('api_device_denied')
    try:
        ip = address(ctx.get('peer'))
        if ip.is_unspecified or ip.is_multicast or str(ip) != ctx.get('ip'):
            raise ValueError
    except ValueError:
        raise Denied('source_denied') from None
    reg = enrollment.issued(db, ctx['certificate'])
    if reg['state'] != 'active' or not reg['uid'] or reg['uid'].startswith('editor:'):
        raise Denied('api_device_denied')
    uid, record = auth.users_db.get_user(user_id=reg['uid'])
    if (uid != reg['uid'] or not record or record.get('disabled') or record.get('admin') or
            not record.get('passkey_only') or record['username'] != reg['username']):
        raise Denied('account_restricted')
    ctx['staff_name'] = reg['username']
    policy = auth.store.check_user(db, ctx, uid, False)
    return reg, policy


def check_binding(row, reg, ctx):
    if not row or row['registration'] != reg['id'] or row['uid'] != reg['uid']:
        raise Denied('api_device_denied')
    if row['ip'] != ctx['ip']:
        raise Denied('api_ip_denied')


def enabled(p):
    if not p['employee_api'] or not p['program']:
        raise Denied('api_ineligible')
    if not p['programmatic_api_enabled']:
        raise Denied('PROGRAMMATIC_API_DISABLED')


def submit_enabled(p):
    return p['employee_submit'] and not (p['maintenance_pause'] or p['pause_api_submit'] or p['employee_pause']) and p['web_submit']


def current(db, uid):
    return db.execute('SELECT * FROM employee_grants WHERE uid=? AND revoked IS NULL', (uid,)).fetchone()


def pending(auth, row, now):
    if not row['pickup'] or row['issued']+PICKUP_SECONDS <= now:
        return False
    try:
        # A rotated or ephemeral pickup key ends collection. Never extend the deadline.
        auth.pickup.decrypt(row['pickup'], ttl=PICKUP_SECONDS)
        return True
    except InvalidToken:
        return False


def allow_package(auth, db, ctx, reg, policy):
    enabled(policy)
    require_proof(db, ctx, reg['uid'])
    row = current(db, reg['uid'])
    check_binding(row, reg, ctx)
    if not row['last'] and not pending(auth, row, time.time()):
        raise Denied('activation_expired')


def portal(auth, ctx, sid, uid, action='status', otp=''):
    store = auth.store
    with store.db(action != 'status') as db:
        reg, p = device(auth, db, ctx)
        now = time.time()
        if uid != reg['uid'] or not db.execute(
                'SELECT 1 FROM sessions WHERE id=? AND uid=? AND admin=0 AND until>?', (sid, uid, now)).fetchone():
            raise Denied('login_required', 401)
        row = current(db, uid)
        bound = db.execute('SELECT * FROM employee_binding WHERE uid=?', (uid,)).fetchone()
        if action == 'revoke':
            revoke(db, uid)
            store.log(db, ctx, 'employee_revoke', reg['username'])
            return {'revoked': True}
        if action in ('mac_download','windows_download'):
            allow_package(auth, db, ctx, reg, p)
            return {'allowed': True}
        if action == 'apply':
            enabled(p)
            require_proof(db, ctx, uid)
            if bound:
                check_binding(bound, reg, ctx)
            if row and (row['last'] or pending(auth, row, now)):
                return {'state': 'active' if row['last'] else 'pending'}
            if not isinstance(otp, str) or not store.verify(db, uid, otp, ctx, allow_recovery=False):
                result = store.wrong(db, uid, ctx, p)
                return dict(error='invalid_otp', message=result['error'], status=result['status'])
            revoke(db, uid)
            key = secrets.token_hex(12)
            token = issue_token(key)
            db.execute('INSERT OR IGNORE INTO employee_binding VALUES(?,?,?)', (uid, reg['id'], ctx['ip']))
            db.execute('INSERT INTO employee_grants VALUES(?,?,?,?,?,?,?,NULL,NULL)',
                       (key, uid, reg['id'], ctx['ip'], now, digest(token), auth.pickup.encrypt(token.encode())))
            store.log(db, ctx, 'employee_issue', reg['username'], key[-8:])
            return {'state': 'pending'}
        if action != 'status':
            raise Denied('invalid_request', 400)
        return dict(verified=verified(ctx['certificate']), eligible=p['employee_api'] and p['program'], enabled=p['programmatic_api_enabled'],
                    submit=submit_enabled(p), ip=ctx['ip'], bound_ip=bound['ip'] if bound else None,
                    asset=reg['asset'], device=ctx['certificate'][-12:], device_match=not bound or bound['registration']==reg['id'],
                    pickup_until=row['issued']+PICKUP_SECONDS if row and not row['last'] else None,
                    issued=row['issued'] if row else None, last=row['last'] if row else None,
                    state='inactive' if not row else 'active' if row['last'] else
                    'pending' if pending(auth, row, now) else 'expired')


def check_device(auth, ctx):
    """Check only the presented mTLS identity. Never issue, bind or consume a grant."""
    with auth.store.db(True) as db:
        reg, policy = device(auth, db, ctx)
        enabled(policy)
        require_proof(db, ctx, reg['uid'])
        bound = db.execute('SELECT * FROM employee_binding WHERE uid=?', (reg['uid'],)).fetchone()
        if bound:
            check_binding(bound, reg, ctx)
        auth.store.log(db, ctx, 'employee_device_check', reg['username'])
        return reg['uid'], policy, reg['asset']


def bootstrap(auth, ctx):
    """Authorize only the public client archive. Never collect or activate a key here."""
    with auth.store.db(True) as db:
        reg, policy = device(auth, db, ctx)
        allow_package(auth, db, ctx, reg, policy)
        auth.store.log(db, ctx, 'employee_client', reg['username'])
        return reg['uid'], policy


def pickup(auth, ctx):
    with auth.store.db(True) as db:
        reg, p = device(auth, db, ctx)
        enabled(p)
        require_proof(db, ctx, reg['uid'])
        row = current(db, reg['uid'])
        if not row or not row['pickup'] or row['last']:
            raise Denied('activation_required')
        check_binding(row, reg, ctx)
        if time.time() >= row['issued'] + PICKUP_SECONDS:
            raise Denied('activation_expired')
        try:
            token = auth.pickup.decrypt(row['pickup'], ttl=PICKUP_SECONDS).decode()
        except InvalidToken:
            raise Denied('activation_expired') from None
        if not secrets.compare_digest(digest(token), row['proof']):
            raise Denied('activation_expired')
        auth.store.log(db, ctx, 'employee_pickup', reg['username'], row['id'][-8:])
        return {'credential': token}


def authorize(auth, ctx, headers, scope, *, reserve=None, preview=False):
    values = headers.getall('Authorization', [])
    key = len(values) == 1 and re.fullmatch(r'Bearer am_live_([0-9a-f]{24})\.[\w-]{43}', values[0], re.ASCII)
    if not key:
        raise Denied('invalid_api_key', 401)
    with auth.store.db(True) as db:
        reg, p = device(auth, db, ctx)
        enabled(p)
        require_proof(db, ctx, reg['uid'])
        row = db.execute('SELECT * FROM employee_grants WHERE id=?', (key[1],)).fetchone()
        if not row or row['revoked'] or not secrets.compare_digest(row['proof'] or '', digest(values[0][7:])):
            raise Denied('api_key_revoked' if row and row['revoked'] else 'invalid_api_key', 401)
        check_binding(row, reg, ctx)
        now = time.time()
        if not row['last']:
            if now >= row['issued'] + PICKUP_SECONDS:
                raise Denied('activation_expired')
            if scope != 'me':
                raise Denied('activation_required')
        if scope == 'submit' and p['maintenance_pause']:
            raise Denied('maintenance_paused', 423)
        if scope == 'submit' and not submit_enabled(p):
            raise Denied('api_prompt_paused')
        if not scope or not p.get('web_'+scope, True):
            raise Denied('api_scope_denied')
        if not preview:
            db.execute('UPDATE employee_grants SET last=?,pickup=NULL WHERE id=?', (now, row['id']))
            auth.store.log(db, ctx, 'employee_'+scope, reg['username'], row['id'][-8:])
        identity=dict(uid=reg['uid'], username=reg['username'], ip=row['ip'], key=row['id'][-8:],
                    asset=reg['asset'], device=ctx['certificate'][-12:], issued=row['issued'], eligible=True, query=True,
                    ip_match=True, device_valid=True, maintenance=p['maintenance_pause'], submit=submit_enabled(p))
        # Serialize the final admission decision with revocation and policy writes. No network I/O here.
        if reserve:
            return reserve(identity,p)
        return identity,p


def report(db):
    rows = [dict(r) for r in db.execute('''SELECT b.uid,b.ip,e.asset,e.cert,substr(e.cert,-12) device,
        (e.state='active' AND d.expires>?) device_valid,d.expires,substr(g.id,-8) key_id,g.issued,g.last,
        (g.last IS NOT NULL AND g.proof IS NOT NULL) active FROM employee_binding b
        LEFT JOIN employee_grants g ON g.uid=b.uid AND g.revoked IS NULL
        LEFT JOIN enrollments e ON e.id=b.registration LEFT JOIN device_requests d ON d.id=e.id''', (time.time(),))]
    for row in rows:
        row['verified'] = verified(row.pop('cert'))
    return rows
