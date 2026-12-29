"""Offline TOTP. All state transitions run under the shared SQLite writer lock."""

import os
from pathlib import Path
import secrets
import time
import re
import pyotp
import qrcode
from cryptography.fernet import Fernet, InvalidToken
from .identity import digest

SCHEMA = """
CREATE TABLE IF NOT EXISTS factors(uid TEXT PRIMARY KEY, secret BLOB, bound REAL, verified REAL, step INTEGER);
CREATE TABLE IF NOT EXISTS invites(uid TEXT PRIMARY KEY, proof TEXT, expires REAL, failures INTEGER);
CREATE TABLE IF NOT EXISTS challenges(proof TEXT PRIMARY KEY,uid TEXT,stamp TEXT,ip TEXT,purpose TEXT,expires REAL,secret BLOB);
CREATE INDEX IF NOT EXISTS challenge_user ON challenges(uid);
CREATE TABLE IF NOT EXISTS recovery(uid TEXT,proof TEXT,PRIMARY KEY(uid,proof));
CREATE TABLE IF NOT EXISTS cooling(uid TEXT PRIMARY KEY, failures INTEGER, until REAL);
CREATE TABLE IF NOT EXISTS trusted(device TEXT PRIMARY KEY,stamp TEXT,until REAL);
CREATE TABLE IF NOT EXISTS authenticated(sid TEXT PRIMARY KEY,stamp TEXT,mfa INTEGER);
"""


def stamp(record):
    return digest(
        str(
            (
                record["username"],
                record.get("password"),
                record.get("token_version"),
                bool(record.get("admin")),
            )
        )
    )


def qr(secret, name):
    code = qrcode.QRCode(box_size=4, border=4)
    code.add_data(pyotp.TOTP(secret).provisioning_uri(name=name, issuer_name="ComfyUI"))
    return ["".join("1" if cell else "0" for cell in row) for row in code.get_matrix()]


def required(p, admin):
    return admin or p["mfa"] == "all" or (p["mfa"] == "selected" and p["require_mfa"])


class MFA:
    @property
    def key_file(self):
        directory = os.environ.get('AM_CREDENTIALS_DIRECTORY')
        if directory is not None:
            if not Path(directory).is_absolute():
                raise ValueError('AM_CREDENTIALS_DIRECTORY must be absolute')
            return Path(directory) / 'totp.key'
        return self.root.parent / "security-keys" / "totp.key"

    def provision(self):
        # Local console only. Never silently replace a lost encryption key.
        if 'AM_CREDENTIALS_DIRECTORY' in os.environ:
            Fernet(self.key_file.read_bytes())
            return
        self.key_file.parent.mkdir(mode=0o700, exist_ok=True)
        with self.db(True) as db:
            if not self.key_file.exists():
                if db.execute(
                    "SELECT 1 FROM factors WHERE secret IS NOT NULL LIMIT 1"
                ).fetchone():
                    raise OSError("Restore original MFA key")
                with os.fdopen(
                    os.open(self.key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                    "wb",
                ) as f:
                    f.write(Fernet.generate_key())
            Fernet(self.key_file.read_bytes())

    def seal(self, uid, secret):
        return Fernet(self.key_file.read_bytes()).encrypt((uid + ":" + secret).encode())

    def open_secret(self, uid, value):
        try:
            owner, secret = (
                Fernet(self.key_file.read_bytes())
                .decrypt(value)
                .decode()
                .rsplit(":", 1)
            )
            if owner != uid:
                raise InvalidToken
            return secret
        except (InvalidToken, ValueError):
            raise OSError("MFA key unavailable") from None

    def clear_user(self, db, uid):
        db.execute("DELETE FROM sessions WHERE uid=?", (uid,))
        db.execute("UPDATE devices SET state='revoked',proof=NULL WHERE uid=?", (uid,))
        db.execute("DELETE FROM challenges WHERE uid=?", (uid,))

    def invite(self, db, uid, reset=False):
        from . import Denied

        if reset:
            from .api_keys import revoke_all
            revoke_all(db, uid)
            self.clear_user(db, uid)
            db.execute("DELETE FROM recovery WHERE uid=?", (uid,))
            db.execute("DELETE FROM cooling WHERE uid=?", (uid,))
            db.execute("INSERT OR REPLACE INTO factors(uid) VALUES(?)", (uid,))
        elif db.execute(
            "SELECT 1 FROM factors WHERE uid=? AND secret IS NOT NULL", (uid,)
        ).fetchone():
            raise Denied("already_enrolled")
        code = secrets.token_hex(16)
        db.execute("DELETE FROM challenges WHERE uid=?", (uid,))
        db.execute(
            "INSERT OR REPLACE INTO invites VALUES(?,?,?,0)",
            (uid, digest(code), time.time() + 900),
        )
        return code

    def recovery_codes(self, db, uid):
        values = ["-".join(secrets.token_hex(3) for _ in range(3)) for _ in range(10)]
        db.execute("DELETE FROM recovery WHERE uid=?", (uid,))
        db.executemany(
            "INSERT INTO recovery VALUES(?,?)", [(uid, digest(x)) for x in values]
        )
        return values

    def check_cooldown(self, db, uid):
        from . import Denied

        r = db.execute("SELECT until FROM cooling WHERE uid=?", (uid,)).fetchone()
        if r and r[0] > time.time():
            raise Denied(
                "MFA 冷却中，请在 %d 秒后重试" % int(r[0] - time.time() + 1), 429
            )
        if r and r[0]:
            db.execute("DELETE FROM cooling WHERE uid=?", (uid,))

    def wrong(self, db, uid, ctx, p):
        db.execute(
            "INSERT INTO cooling VALUES(?,1,0) ON CONFLICT(uid) DO UPDATE SET failures=failures+1",
            (uid,),
        )
        n = db.execute("SELECT failures FROM cooling WHERE uid=?", (uid,)).fetchone()[0]
        self.log(db, ctx, "mfa_failure", uid)
        if n >= p["mfa_attempts"]:
            db.execute(
                "UPDATE cooling SET until=? WHERE uid=?",
                (time.time() + 60 * p["mfa_cooldown"], uid),
            )
            db.execute("DELETE FROM challenges WHERE uid=?", (uid,))
            return {"error": f"验证失败，冷却 {p['mfa_cooldown']} 分钟", "status": 429}
        return {
            "error": f"验证失败或验证码已使用，还可尝试 {p['mfa_attempts'] - n} 次",
            "status": 403,
        }

    @staticmethod
    def step(secret, code, now, previous):
        if not re.fullmatch("[0-9]{6}", code):
            return None
        totp = pyotp.TOTP(secret)
        for step in (int(now // 30), int(now // 30) - 1, int(now // 30) + 1):
            if step > previous and secrets.compare_digest(totp.at(step * 30), code):
                return step
        return None

    def verify(self, db, uid, code, ctx, allow_recovery=False):
        now = time.time()
        self.check_cooldown(db, uid)
        row = db.execute("SELECT * FROM factors WHERE uid=?", (uid,)).fetchone()
        if not row or not row["secret"]:
            return False
        step = self.step(self.open_secret(uid, row["secret"]), code, now, row["step"])
        if step is None:
            if (
                not allow_recovery
                or not db.execute(
                    "DELETE FROM recovery WHERE uid=? AND proof=?", (uid, digest(code))
                ).rowcount
            ):
                return False
            self.log(db, ctx, "recovery_used", uid)
            step = row["step"]
        db.execute("UPDATE factors SET step=?,verified=? WHERE uid=?", (step, now, uid))
        db.execute("DELETE FROM cooling WHERE uid=?", (uid,))
        return True

    def challenge(self, db, ctx, uid, record, purpose, p, token, code):
        from . import Denied

        now = time.time()
        self.check_cooldown(db, uid)
        factor = db.execute("SELECT secret FROM factors WHERE uid=?", (uid,)).fetchone()
        bound = bool(factor and factor[0])
        if not token:
            if (
                db.execute(
                    "SELECT count(*) FROM challenges WHERE uid=? AND expires>?",
                    (uid, now),
                ).fetchone()[0]
                >= 12
            ):
                raise Denied("登录验证请求过多，请在 3 分钟后重试", 429)
            token = secrets.token_urlsafe(32)
            db.execute("DELETE FROM challenges WHERE expires<?", (now,))
            db.execute(
                "INSERT INTO challenges VALUES(?,?,?,?,?,?,NULL)",
                (digest(token), uid, stamp(record), ctx["ip"], purpose, now + 180),
            )
            # A reset leaves an empty factor row and must never reopen self-service.
            if (
                factor is None
                and (p["self_enroll"] or purpose.startswith(("passkey:", "device:")))
                and not db.execute(
                    "SELECT 1 FROM invites WHERE uid=? AND expires>?", (uid, now)
                ).fetchone()
            ):
                secret = pyotp.random_base32()
                db.execute(
                    "UPDATE challenges SET secret=? WHERE proof=?",
                    (self.seal(uid, secret), digest(token)),
                )
                self.log(db, ctx, "self_enrollment_started", uid)
                return dict(stage="bind", challenge=token, secret=secret)
            return dict(stage="verify" if bound else "invite", challenge=token)
        row = db.execute(
            "SELECT * FROM challenges WHERE proof=? AND uid=? AND stamp=? AND ip=? AND purpose=? AND expires>?",
            (digest(token), uid, stamp(record), ctx["ip"], purpose, now),
        ).fetchone()
        if not row:
            raise Denied("验证已过期，请重新登录", 401)
        if bound:
            if not self.verify(db, uid, code, ctx, purpose != "renew" and not purpose.startswith("device:")):
                return self.wrong(db, uid, ctx, p)
            db.execute("DELETE FROM challenges WHERE proof=?", (digest(token),))
            self.log(db, ctx, "mfa_verified", uid)
            if purpose == "renew":
                self.log(db, ctx, "recovery_rotated", uid)
                return dict(recovery=self.recovery_codes(db, uid))
            return {}
        if not row["secret"]:
            valid = db.execute(
                "DELETE FROM invites WHERE uid=? AND proof=? AND expires>? AND failures<5",
                (uid, digest(code), now),
            ).rowcount
            if not valid:
                db.execute("UPDATE invites SET failures=failures+1 WHERE uid=?", (uid,))
                return self.wrong(db, uid, ctx, p)
            secret = pyotp.random_base32()
            new = secrets.token_urlsafe(32)
            db.execute(
                "UPDATE challenges SET proof=?,secret=?,expires=? WHERE proof=?",
                (digest(new), self.seal(uid, secret), now + 180, digest(token)),
            )
            return dict(stage="bind", challenge=new, secret=secret)
        secret = self.open_secret(uid, row["secret"])
        step = self.step(secret, code, now, -1)
        if step is None:
            return self.wrong(db, uid, ctx, p)
        self.clear_user(db, uid)
        db.execute("DELETE FROM cooling WHERE uid=?", (uid,))
        db.execute(
            "INSERT OR REPLACE INTO factors VALUES(?,?,?,?,?)",
            (uid, row["secret"], now, now, step),
        )
        self.log(db, ctx, "mfa_bound", uid)
        if purpose.startswith('device:'):
            db.execute('DELETE FROM recovery WHERE uid=?', (uid,))
            return {}
        return dict(recovery=self.recovery_codes(db, uid))
