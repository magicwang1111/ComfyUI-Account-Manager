"""Shared program credentials. A certificate identifies an API device independently of browser cookies."""
import hashlib
import ipaddress
import json
import re
import secrets
import time
from urllib.parse import unquote_to_bytes

from cryptography import x509
from cryptography.hazmat.primitives import hashes

from .identity import digest
from .source import matches

SCHEMA = """
CREATE TABLE IF NOT EXISTS api_vault(id TEXT PRIMARY KEY, ciphertext BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS api_requests(
    id TEXT PRIMARY KEY, uid TEXT NOT NULL, browser TEXT NOT NULL, stamp TEXT NOT NULL,
    fingerprint TEXT NOT NULL, ip TEXT NOT NULL, port INTEGER NOT NULL, label TEXT NOT NULL,
    scopes TEXT NOT NULL, created REAL NOT NULL, until REAL NOT NULL, state TEXT NOT NULL,
    device TEXT, expires REAL, key_id TEXT);
CREATE INDEX IF NOT EXISTS api_request_owner ON api_requests(uid,created);
CREATE INDEX IF NOT EXISTS api_request_queue ON api_requests(state,until);
CREATE TRIGGER IF NOT EXISTS close_browser_applications AFTER UPDATE OF state ON devices
WHEN NEW.state!='active' BEGIN
    UPDATE api_requests SET state='cancelled' WHERE browser=NEW.id AND state IN ('pending','approved');
END;
CREATE TABLE IF NOT EXISTS api_devices(
    id TEXT PRIMARY KEY, uid TEXT NOT NULL, label TEXT NOT NULL, fingerprint TEXT NOT NULL,
    created REAL, revoked REAL);
CREATE UNIQUE INDEX IF NOT EXISTS active_certificate ON api_devices(fingerprint) WHERE revoked IS NULL;
CREATE TABLE IF NOT EXISTS api_keys(
    id TEXT PRIMARY KEY, uid TEXT NOT NULL, device TEXT NOT NULL, label TEXT NOT NULL,
    proof TEXT, networks TEXT, ports TEXT, scopes TEXT, created REAL, issued REAL,
    expires REAL, last REAL, state TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS erase_revoked_key AFTER UPDATE OF state ON api_keys
WHEN NEW.state='revoked' BEGIN DELETE FROM api_vault WHERE id=NEW.id; END;
CREATE INDEX IF NOT EXISTS api_owner ON api_keys(uid,device);
"""
SCOPES = {'upload', 'submit', 'jobs', 'history', 'download'}
ACTIONS = {'api_reveal', 'api_device', 'api_remove_device', 'api_create', 'api_edit', 'api_rotate',
           'api_pause', 'api_resume', 'api_revoke', 'api_revoke_all'}


def issue_token(key):
    return 'am_live_' + key + '.' + secrets.token_urlsafe(32)


def revoke_all(db, uid):
    from . import employee
    employee.revoke(db, uid)
    db.execute("UPDATE api_requests SET state='cancelled' WHERE uid=? AND state IN ('pending','approved')", (uid,))
    db.execute("UPDATE api_keys SET state='revoked',proof=NULL WHERE uid=?", (uid,))


def label(data):
    value = data['label'].strip()
    if not 1 <= len(value) <= 80 or not value.isprintable() or 'am_live_' in value:
        raise ValueError('label')
    return value


def permissions(data):
    networks, ports, scopes = (data[k] for k in ('networks', 'ports', 'scopes'))
    if not all(isinstance(v, list) and 1 <= len(v) <= 64 for v in (networks, ports, scopes)):
        raise ValueError('permissions')
    if any(type(p) is not int or p not in range(8180, 8188) for p in ports) or not set(scopes) <= SCOPES:
        raise ValueError('permissions')
    if any(not isinstance(n, str) or not ipaddress.ip_network(n).prefixlen for n in networks):
        raise ValueError('networks')
    expires = data.get('expires')
    if expires is not None and (type(expires) is not int or not time.time() < expires < 253402300800):
        raise ValueError('expires')
    return json.dumps(networks), json.dumps(ports), json.dumps(scopes), expires


def manage(store, db, uid, data, *, reserved_id=None, vault=None):
    from . import Denied

    op, now = data['action'], time.time()
    key = data.get('id', '')
    if op == 'api_revoke_all':
        revoke_all(db, uid)
        return {}
    if op == 'api_remove_device':
        if not db.execute('UPDATE api_devices SET revoked=? WHERE id=? AND uid=? AND revoked IS NULL',
                          (now, key, uid)).rowcount:
            raise ValueError('device')
        db.execute("UPDATE api_keys SET state='revoked',proof=NULL WHERE device=?", (key,))
        db.execute("""UPDATE api_requests SET state='cancelled' WHERE state IN ('pending','approved')
                      AND (device=? OR fingerprint=(SELECT fingerprint FROM api_devices WHERE id=?))""", (key, key))
        return {'id': key}
    if op in ('api_device', 'api_create', 'api_edit', 'api_resume', 'api_rotate') and store.policy(db, uid)['disabled']:
        raise Denied('account_restricted')
    if op == 'api_device':
        fingerprint = data['fingerprint'].replace(':', '').lower().strip()
        if not re.fullmatch('[0-9a-f]{64}', fingerprint):
            raise ValueError('certificate')
        device = secrets.token_hex(12)
        if not db.execute('INSERT OR IGNORE INTO api_devices VALUES(?,?,?,?,?,NULL)',
                          (device, uid, label(data), fingerprint, now)).rowcount:
            raise Denied('certificate_already_registered', 409)
        return {'id': device}
    if op != 'api_create':
        row = db.execute('SELECT * FROM api_keys WHERE id=? AND uid=?', (key, uid)).fetchone()
        if not row or row['state'] == 'revoked':
            raise Denied('key_unavailable', 409)
    managed = op not in ('api_create','api_device') and db.execute(
        'SELECT 1 FROM api_vault WHERE id=?', (key,)).fetchone()
    if managed and op in ('api_edit','api_rotate') and not vault:
        raise Denied('secure_account_required')
    if op in ('api_pause', 'api_resume', 'api_revoke'):
        state = {'api_pause': 'paused', 'api_resume': 'active', 'api_revoke': 'revoked'}[op]
        db.execute('UPDATE api_keys SET state=?,proof=? WHERE id=?',
                   (state, None if state == 'revoked' else row['proof'], key))
        return {'id': key}
    if op in ('api_create', 'api_edit'):
        device = data['device']
        target = db.execute('SELECT fingerprint FROM api_devices WHERE id=? AND uid=? AND revoked IS NULL',
                            (device, uid)).fetchone()
        if not target or target[0].startswith('gateway:') != bool(managed or reserved_id and vault):
            raise ValueError('device')
        values = permissions(data)
        if op == 'api_edit':
            db.execute('UPDATE api_keys SET device=?,label=?,networks=?,ports=?,scopes=?,expires=? WHERE id=?',
                       (device, label(data), *values, key))
            return {'id': key}
        key = reserved_id or secrets.token_hex(12)
        db.execute("INSERT INTO api_keys VALUES(?,?,?,?,NULL,?,?,?,?,?,?,NULL,'active')",
                   (key, uid, device, label(data), *values[:3], now, now, values[3]))
    elif op != 'api_rotate':
        raise ValueError('action')
    token = issue_token(key)
    db.execute('UPDATE api_keys SET proof=?,issued=?,last=NULL WHERE id=?', (digest(token), now, key))
    if managed or (vault and reserved_id):
        from .vault import save
        save(db, vault, uid, key, token)
        return {'id': key}
    return {'id': key, 'secret': token}


def certificate(request, proxies):
    ctx = request['security']
    if ctx['trusted'] and matches(ctx['peer'], proxies):
        headers = request.headers
        cert = headers.getall('X-AM-Client-Cert', [])
        if (headers.getall('X-AM-Client-Verify', []) != ['SUCCESS'] or len(cert) != 1
                or len(cert[0]) > 8192 or not headers.get('X-Forwarded-For')):
            return ''
        try:
            return x509.load_pem_x509_certificate(unquote_to_bytes(cert[0])).fingerprint(hashes.SHA256()).hex()
        except ValueError:
            return ''
    tls = request.transport.get_extra_info('ssl_object')
    der = tls.getpeercert(binary_form=True) if tls else None
    return hashlib.sha256(der).hexdigest() if der else ''


def scope(method, path):
    if method == 'POST':
        return {'/upload/image': 'upload', '/am/api/prompt': 'submit'}.get(path)
    if method == 'GET':
        if re.fullmatch(r'/api/jobs(?:/[\w-]+)?', path):
            return 'jobs'
        if re.fullmatch(r'/history/[\w-]+', path):
            return 'history'
        return {'/view': 'download', '/am/uploads/limits': 'upload'}.get(path)


def authorize(store, users, request):
    from . import Denied

    ctx = request['security']
    relay = request.get('am_gateway')
    if (not ctx['secure'] and not relay) or request.get('am_internal_transport'):
        raise Denied('https_required')
    auth = request.headers.getall('Authorization', [])
    if relay:
        key_id, proof = relay
    else:
        match = len(auth) == 1 and re.fullmatch(r'Bearer am_live_([0-9a-f]{24})\.[\w-]{43}', auth[0], re.ASCII)
        if not match:
            raise Denied('invalid_api_key', 401)
        key_id, proof = match[1], digest(auth[0][7:])
    capability = scope(request.method, request.path)
    now = time.time()
    with store.db(True) as db:
        row = db.execute('''SELECT k.*,d.fingerprint,d.revoked FROM api_keys k JOIN api_devices d
                            ON d.id=k.device AND d.uid=k.uid WHERE k.id=?''', (key_id,)).fetchone()
        if not row or not secrets.compare_digest(row['proof'] or '', proof):
            if row and row['state'] == 'revoked':
                request['am_key_id'] = key_id
                raise Denied('api_key_revoked', 401)
            raise Denied('invalid_api_key', 401)
        request['am_key_id'], request['am_device_id'] = row['id'], row['device']
        uid, record = users.get_user(user_id=row['uid'])
        if not uid or record.get('disabled') or row['state'] != 'active' or row['revoked']:
            raise Denied('api_inactive')
        request['user'] = record['username']
        if row['expires'] and now >= row['expires']:
            raise Denied('api_expired')
        p = store.check_user(db, ctx, uid, False)
        if not p['programmatic_api_enabled'] or not p['program']:
            raise Denied('PROGRAMMATIC_API_DISABLED')
        if not matches(ctx['ip'], json.loads(row['networks'])):
            raise Denied('api_ip_denied')
        if ctx['port'] not in json.loads(row['ports']):
            raise Denied('api_port_denied')
        if capability not in json.loads(row['scopes']) or 'Upgrade' in request.headers or 'X-AM-Web-Grant' in request.headers:
            raise Denied('api_scope_denied')
        if capability == 'submit' and p['pause_api_submit']:
            raise Denied('api_prompt_paused')
        if relay:
            if not row['fingerprint'].startswith('gateway:'):
                raise Denied('api_device_denied')
        elif not secrets.compare_digest(row['fingerprint'], certificate(request, p['mtls_proxies'])):
            raise Denied('api_device_denied')
        if not db.execute("UPDATE api_keys SET last=? WHERE id=? AND state='active' AND proof=? AND device=?",
                          (now, row['id'], row['proof'], row['device'])).rowcount:
            raise Denied('api_inactive')
        store.log(db, ctx, 'api_' + capability, record['username'], row['id'] + ' ' + row['device'])
    return uid, p
