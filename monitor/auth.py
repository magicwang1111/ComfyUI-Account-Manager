"""Purpose-specific sessions; account records are read afresh on every request."""
import hashlib
import json
import secrets
import threading
import time
from collections import OrderedDict, deque
from pathlib import Path

import bcrypt

COOKIE = 'am_monitor_session_v1'


class AuthError(Exception):
    def __init__(self, status, code):
        self.status, self.code = status, code
        super().__init__(code)


def read_accounts(path, passwords=False):
    try:
        with Path(path).open(encoding='utf-8-sig') as handle:
            records = json.load(handle)
        if not isinstance(records, dict) or any(
            not isinstance(v, dict) or not isinstance(v.get('username'), str)
            or ((v.get('admin') or 'password' in v) if v.get('passkey_only') is True
                else not isinstance(v.get('password'), str)) for v in records.values()
        ):
            raise ValueError('account schema')
        if any('admin' in record and not isinstance(record['admin'], bool) for record in records.values()):
            raise ValueError('administrator flag must be a boolean')
        if passwords:
            return records
        return {uid: {'username': r['username'], 'admin': bool(r.get('admin'))}
                for uid, r in records.items()}
    except (OSError, ValueError, UnicodeError) as exc:
        raise AuthError(503, 'accounts_unavailable') from exc


class Auth:
    def __init__(self, path, session_hours=8, clock=time.time):
        self.path, self.clock = path, clock
        self.ttl = session_hours * 3600
        self.sessions = OrderedDict()
        self.attempts = OrderedDict()
        self.lock = threading.RLock()
        self.dummy = bcrypt.hashpw(secrets.token_bytes(24), bcrypt.gensalt())

    @staticmethod
    def fingerprint(record):
        return hashlib.sha256(record['password'].encode()).hexdigest()

    def verify_password(self, username, password, remote):
        if (not isinstance(username, str) or not isinstance(password, str)
                or not 1 <= len(username) <= 256 or not 1 <= len(password.encode()) <= 1024):
            raise AuthError(400, 'invalid_credentials_format')
        now = self.clock()
        with self.lock:
            # Reserve before bcrypt; concurrent requests cannot skip the limit.
            for key, limit in [(('ip', remote), 20), (('account', username), 5)]:
                attempts = self.attempts.setdefault(key, deque())
                while attempts and attempts[0] <= now - 300:
                    attempts.popleft()
                if len(attempts) >= limit:
                    raise AuthError(429, 'login_rate_limited')
            for key in [('ip', remote), ('account', username)]:
                self.attempts[key].append(now)
                self.attempts.move_to_end(key)
            while len(self.attempts) > 4096:
                self.attempts.popitem(last=False)
        accounts = read_accounts(self.path, passwords=True)
        matches = [(uid, r) for uid, r in accounts.items() if r['username'] == username]
        uid, record = matches[0] if len(matches) == 1 else (None, None)
        try:
            # Older Account Manager bcrypt versions accepted longer passwords
            # and hashed their first 72 bytes. Preserve verification of those
            # existing hashes with bcrypt 5, which otherwise raises ValueError.
            valid = bcrypt.checkpw(password.encode()[:72], record['password'].encode() if record and not record.get('passkey_only') else self.dummy)
        except (ValueError, TypeError):
            valid = False
        if not valid:
            raise AuthError(401, 'invalid_credentials')
        if not record.get('admin'):
            raise AuthError(403, 'administrator_required')
        # Re-read after expensive hash: revocation during login must take effect.
        fresh = read_accounts(self.path, passwords=True).get(uid)
        if not fresh or not fresh.get('admin') or fresh['password'] != record['password']:
            raise AuthError(403, 'account_changed')
        return uid,fresh

    def login(self,username,password,remote):
        uid, fresh=self.verify_password(username,password,remote)
        token=secrets.token_urlsafe(48)
        return token,self.establish(uid,fresh,token)

    def establish(self,uid,record,token):
        now=self.clock()
        username=record['username']
        with self.lock:
            for old in list(self.sessions):
                if self.sessions[old]['expires'] <= now:
                    del self.sessions[old]
            while len(self.sessions) >= 1024:
                self.sessions.popitem(last=False)
            self.sessions[token] = {'id': uid, 'fingerprint': self.fingerprint(record), 'expires': now + self.ttl}
            self.attempts.pop(('account', username), None)
        return {'id': uid, 'username': username}

    def validate(self, token):
        with self.lock:
            session = self.sessions.get(token)
            if not session or session['expires'] <= self.clock():
                self.sessions.pop(token, None)
                raise AuthError(401, 'session_expired')
            record = read_accounts(self.path, passwords=True).get(session['id'])
            if not record or not record.get('admin') or self.fingerprint(record) != session['fingerprint']:
                self.sessions.pop(token, None)
                raise AuthError(403, 'account_changed')
            return {'id': session['id'], 'username': record['username']}

    def logout(self, token):
        with self.lock:
            self.sessions.pop(token, None)
