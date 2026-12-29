"""Approval-only enrollment. All decisions run inside the security DB writer lock."""
import re
import secrets
import time
import uuid

from . import Denied

EMPLOYEE_BINDING_SECONDS = 12 * 3600
ACTIONS = {'passkey_approve', 'passkey_reject', 'passkey_reset'}
SCHEMA = '''
CREATE TABLE IF NOT EXISTS enrollments(
    id TEXT PRIMARY KEY, uid TEXT NOT NULL, username TEXT COLLATE NOCASE NOT NULL,
    employee TEXT, asset TEXT, cert TEXT, ip TEXT, created REAL, until REAL,
    state TEXT, actor TEXT, credential BLOB, key_id BLOB UNIQUE, counter INTEGER, last REAL);
CREATE UNIQUE INDEX IF NOT EXISTS enrolled_device ON enrollments(cert)
    WHERE state IN ('pending','approved','active');
CREATE UNIQUE INDEX IF NOT EXISTS enrolled_name ON enrollments(username)
    WHERE state IN ('pending','approved','active');
CREATE TABLE IF NOT EXISTS device_requests(
    id TEXT PRIMARY KEY, proof TEXT UNIQUE, public BLOB UNIQUE, host TEXT, platform TEXT,
    version TEXT, pem TEXT, expires REAL);
CREATE TABLE IF NOT EXISTS ceremonies(
    id TEXT PRIMARY KEY, enrollment TEXT, origin TEXT, purpose TEXT, expires REAL, body TEXT);
'''


def issued(db, fingerprint):
    now = time.time()
    row = db.execute("""SELECT e.* FROM enrollments e JOIN device_requests d USING(id)
                        WHERE e.cert=? AND d.expires>? AND (e.state='active' OR
                        (e.state='approved' AND e.until>?))""", (fingerprint, now, now)).fetchone()
    if not row:
        raise Denied('device_unapproved')
    return row


def resolve(db, cfg, ctx, fingerprint):
    if fingerprint in cfg.devices:
        ctx['asset'] = cfg.devices[fingerprint]
    elif cfg.device_registration:
        ctx['asset'] = issued(db, fingerprint)['asset']
        ctx['registered_device'] = True
    else:
        raise Denied('device_unapproved')
    ctx['certificate'] = fingerprint


def expire(db):
    db.execute("UPDATE enrollments SET state='expired' WHERE state IN ('pending','approved') AND until<=?",
               (time.time(),))


def listing(store):
    with store.db(True) as db:
        expire(db)
        return [dict(r) for r in db.execute('''SELECT id, username, employee, asset, ip, created, until,
                state, last, host, platform, version, expires FROM enrollments
                LEFT JOIN device_requests USING(id) ORDER BY created DESC''')]


def apply(store, users, ctx, username, employee):
    with store.db(True) as db:
        return submit(store, users.load_users(), ctx, username, employee, db)


def submit(store, accounts, ctx, username, employee, db):
    if (not isinstance(username,str) or not re.fullmatch(r'[a-zA-Z][a-zA-Z0-9_]{2,31}',username)
            or not isinstance(employee,str) or not re.fullmatch(r'[\w· .-]{1,48}', employee)
            or not employee.strip()):
        raise Denied('invalid_employee',400)
    expire(db)
    now = time.time()
    old = db.execute("SELECT * FROM enrollments WHERE cert=? AND state IN ('pending','approved','active')",
                     (ctx['certificate'],)).fetchone()
    if old and old['username'] == username and old['employee'] == employee:
        return old['id']
    if old or db.execute("SELECT 1 FROM enrollments WHERE username=? AND state IN ('pending','approved','active')",
                         (username,)).fetchone():
        raise Denied('registration_unavailable',409)
    if db.execute('SELECT count(*) FROM enrollments WHERE cert=? AND created>?',
                  (ctx['certificate'],now-3600)).fetchone()[0] >= 5:
        raise Denied('request_limit',429)
    from ..editor_identity import PREFIX, enabled, factor_owner
    uid = str(uuid.uuid4())
    for existing, account in accounts.items():
        if account['username'].casefold() != username.casefold():
            continue
        if (account.get('admin') is True and enabled(username) and account['username'] == username
                and not account.get('disabled') and ctx.get('port') == 9445 and ctx.get('secure')
                and ctx['certificate'].startswith('pending:')):
            uid = PREFIX + existing
            factor_owner(db, uid, username, now)
            store.check_user(db, ctx, existing, False)
            continue
        if (account.get('admin') or not account.get('passkey_only') or account['username'] != username
                or not db.execute("SELECT 1 FROM enrollments WHERE uid=? AND state='reset'",(existing,)).fetchone()):
            raise Denied('registration_unavailable',409)
        uid = existing
    if enabled(username) and not uid.startswith(PREFIX):
        raise Denied('registration_unavailable',409)
    policy = store.check_user(db,ctx,uid,False)
    if policy['pause_logins']:
        raise Denied('logins_paused')
    rid = secrets.token_hex(16)
    db.execute('''INSERT INTO enrollments(id,uid,username,employee,asset,cert,ip,created,until,state)
                  VALUES(?,?,?,?,?,?,?,?,?,'pending')''',
               (rid,uid,username,employee,ctx['asset'],ctx['certificate'],ctx['ip'],now,now+86400))
    store.log(db,ctx,'passkey_requested',username,rid)
    return rid


def sole_admin(accounts, actor):
    return [uid for uid, record in accounts.items() if record.get('admin') is True] == [actor]


def previous_reset(db, uid):
    return db.execute("""SELECT actor,until FROM enrollments WHERE uid=? AND state='reset'
                         ORDER BY until DESC, rowid DESC LIMIT 1""", (uid,)).fetchone()


def original_factor(db, uid, reset):
    uid = uid.removeprefix('editor:')
    factor = db.execute('SELECT bound FROM factors WHERE uid=? AND secret IS NOT NULL AND bound<=?',
                        (uid,reset['until'])).fetchone()
    if not factor:
        raise Denied('original_mfa_required')
    return factor['bound']


def decide(store, db, ctx, actor, rid, op, *, single_admin=False):
    now = time.time()
    row = db.execute('SELECT * FROM enrollments WHERE id=?',(rid,)).fetchone()
    if not ctx['secure'] or not row or row['uid'] == actor:
        raise Denied('request_unavailable',409)
    uid = row['uid']
    editor = uid.startswith('editor:')
    if editor:
        from ..editor_identity import factor_owner
        if (ctx.get('editor_review') != actor or ctx.get('port') != 8191 or uid != 'editor:' + actor
                or not db.execute('SELECT 1 FROM device_requests WHERE id=?', (rid,)).fetchone()):
            raise Denied('original_admin_required')
        if op == 'passkey_approve':
            factor_owner(db, uid, row['username'], row['created'])
    if op == 'passkey_reset':
        if row['state'] != 'active':
            raise Denied('request_unavailable',409)
        store.clear_user(db,uid)
        db.execute("UPDATE enrollments SET state='reset', actor=?, credential=NULL, until=? WHERE id=?",
                   (actor,now,rid))
        db.execute('DELETE FROM ceremonies WHERE enrollment=?',(rid,))
    else:
        cancelling = op == 'passkey_reject' and row['state'] == 'approved'
        if (not cancelling and row['state'] != 'pending') or row['until'] <= now:
            raise Denied('request_unavailable',409)
        if cancelling:
            db.execute('DELETE FROM ceremonies WHERE enrollment=?',(rid,))
        approved = op == 'passkey_approve'
        until = now
        if approved:
            previous = previous_reset(db,uid)
            if previous and previous['actor'] == actor:
                if not single_admin:
                    raise Denied('second_reviewer_required')
                original_factor(db,uid,previous)
                store.log(db,ctx,'passkey_single_admin_review',row['username'],rid+' '+actor)
            device = db.execute('SELECT 1 FROM device_requests WHERE id=?', (rid,)).fetchone()
            if device:
                if not ctx.get('device_registration') or row['asset'] in ctx['inventory'].values():
                    raise Denied('device_unapproved')
            elif ctx['inventory'].get(row['cert']) != row['asset']:
                raise Denied('device_unapproved')
            until = now + (EMPLOYEE_BINDING_SECONDS if device and not editor else 10 * 60)
        db.execute('UPDATE enrollments SET state=?, actor=?, until=? WHERE id=?',
                   ('approved' if approved else 'rejected', actor, until, rid))
    store.log(db,ctx,op,row['username'],rid+' '+actor)
