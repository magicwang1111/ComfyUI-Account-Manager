"""Opt-in projection for a single 114 administrator's non-privileged editor."""
import os
import secrets
import time

from .security import Denied
from .security.identity import digest
from .security.mfa import stamp


PREFIX = 'editor:'


def enabled(name):
    return bool(name and os.environ.get('AM_114_EDITOR_ADMIN') == name)


def factor_owner(db, uid, name, before):
    owner = uid[len(PREFIX):]
    if (not enabled(name) or not owner or not db.execute(
            'SELECT 1 FROM factors WHERE uid=? AND secret IS NOT NULL AND bound<=?',
            (owner, before)).fetchone()):
        raise Denied('original_mfa_required')
    return owner


def editor_record(store, users_db, uid):
    if not uid.startswith(PREFIX):
        return users_db.get_user(user_id=uid)
    owner, account = users_db.get_user(user_id=uid[len(PREFIX):])
    if (not owner or owner != uid[len(PREFIX):] or account.get('admin') is not True
            or account.get('disabled') or not enabled(account.get('username'))):
        raise Denied('account_changed')
    name = account['username']
    with store.db() as db:
        row = db.execute("SELECT id,created FROM enrollments WHERE uid=? AND username=? AND actor=? "
                         "AND state IN ('approved','active')", (uid,name,owner)).fetchone()
        if not row:
            raise Denied('device_unapproved')
        factor_owner(db, uid, name, row['created'])
    return uid, dict(username=name, passkey_only=True, admin=False,
                     token_version=digest(row['id'] + stamp(account)))


def challenge(store, db, ctx, uid, record, purpose, policy, token, code, enrollment):
    now = time.time()
    owner = factor_owner(db, uid, record['username'], enrollment['created'])
    if (enrollment['actor'] != owner or ctx.get('port') != 443 or not ctx.get('secure')
            or ctx.get('origin') != 'https://172.16.4.114'):
        raise Denied('device_unapproved')
    store.check_user(db, ctx, owner, False)
    store.check_cooldown(db, uid)
    if not token:
        if db.execute('SELECT count(*) FROM challenges WHERE uid=? AND expires>?', (uid, now)).fetchone()[0] >= 12:
            raise Denied('request_limit', 429)
        token = secrets.token_urlsafe(32)
        db.execute('DELETE FROM challenges WHERE uid=? AND expires<?', (uid, now))
        db.execute('INSERT INTO challenges VALUES(?,?,?,?,?,?,NULL)',
                   (digest(token), uid, stamp(record), ctx['ip'], purpose, now+180))
        return dict(stage='verify', challenge=token)
    if not db.execute('SELECT 1 FROM challenges WHERE proof=? AND uid=? AND stamp=? AND ip=? '
                      'AND purpose=? AND expires>? AND secret IS NULL',
                      (digest(token), uid, stamp(record), ctx['ip'], purpose, now)).fetchone():
        raise Denied('invalid_challenge', 401)
    if not store.verify(db, owner, code, ctx, allow_recovery=False):
        return store.wrong(db, uid, ctx, policy)
    db.execute('DELETE FROM challenges WHERE uid=?', (uid,))
    db.execute('DELETE FROM cooling WHERE uid=?', (uid,))
    store.log(db, ctx, 'editor_mfa_verified', uid)
    return {}
