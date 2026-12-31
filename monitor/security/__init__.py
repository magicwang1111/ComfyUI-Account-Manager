from contextlib import closing, contextmanager
from pathlib import Path
import json
import sqlite3
import time

from .api_keys import SCHEMA as API_SCHEMA
from .identity import Identity, SCHEMA
from .mfa import MFA, SCHEMA as MFA_SCHEMA
from .source import matches, source
from .traffic import SCHEMA as TRAFFIC_SCHEMA, Traffic

DEFAULTS = dict(
    mode="observe",
    ws=12,
    uploads=3,
    streams=6,
    idle_seconds=60,
    idle_hard=64,
    rpm=1200,
    admin_rpm=1800,
    static_rpm=6000,
    mfa="all",
    mtls_proxies=[],
    pause_api_submit=False,
    maintenance_pause=False,
    strict_access=False,
    pause_logins=False,
    self_enroll=True,
    require_mfa=False,
    mfa_attempts=5,
    mfa_cooldown=15,
    trust_days=7,
    reject_legacy=False,
    reject_user_legacy=False,
    allow=[],
    deny=[],
    proxies=[],
    disabled=False,
    devices=True,
    max_devices=1,
    max_sessions=1,
    idle_days=30,
    bind_ip=False,
    program=False,
    employee_api=False,
    employee_pause=False,
    employee_submit=False,
    employee_inflight=7,  # leave one of the eight per-workspace queue slots for the canvas
    programmatic_api_enabled=False,
    web_submit=True,
    web_upload=True,
    web_history=True,
    web_view=True,
    cooldown=5,
    failures=15,
    account_failures=5,
    accounts=4,
    ban_minutes=30,
    retention=90,
)


class Denied(Exception):
    def __init__(self, reason, status=403):
        self.reason, self.status = reason, status
        super().__init__(reason)


class Store(Identity, MFA):
    def __init__(self, users):
        self.root = Path(users).resolve().parent / "security-data"
        self.file = self.root / "security.sqlite3"
        self.ready = False
        self.traffic = Traffic()

    def initialize(self):
        from .employee import SCHEMA as EMPLOYEE_SCHEMA
        from .enrollment import SCHEMA as ENROLLMENT_SCHEMA
        self.root.mkdir(mode=0o700, exist_ok=True)
        marker = self.root / "initialized"
        if marker.exists() and not self.file.stat().st_size:
            raise OSError("security database unavailable")
        with closing(sqlite3.connect(self.file, timeout=5)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            if marker.exists():
                db.execute("SELECT version FROM policy LIMIT 1")
            db.executescript(
                SCHEMA
                + API_SCHEMA
                + MFA_SCHEMA
                + ENROLLMENT_SCHEMA
                + EMPLOYEE_SCHEMA
                + TRAFFIC_SCHEMA
                + """
            CREATE TABLE IF NOT EXISTS policy(uid TEXT PRIMARY KEY, body TEXT, version INTEGER);
            CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, at REAL, kind TEXT, name TEXT,
                ip TEXT, peer TEXT, port INTEGER, detail TEXT);
            CREATE INDEX IF NOT EXISTS by_ip ON events(ip,at);
            CREATE INDEX IF NOT EXISTS by_name ON events(name,at);
            CREATE INDEX IF NOT EXISTS by_time ON events(at);
            CREATE TABLE IF NOT EXISTS bans(ip TEXT PRIMARY KEY, until REAL);
            """
            )
            marker.touch(mode=0o600)
        self.ready = True

    @contextmanager
    def db(self, write=False):
        if not self.ready:
            self.initialize()
        with closing(
            sqlite3.connect(self.file.as_uri() + "?mode=rw", uri=True, timeout=2)
        ) as db:
            db.row_factory = sqlite3.Row
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db

    @staticmethod
    def policy(db, uid=""):
        result = DEFAULTS.copy()
        for row in db.execute(
            "SELECT body FROM policy WHERE uid IN (?,?) ORDER BY uid", ("", uid)
        ):
            result.update(json.loads(row[0]))
        if result["strict_access"]:
            result.update(mfa="all", self_enroll=False)
        return result

    @staticmethod
    def log(db, ctx, kind, name="", detail=""):
        return db.execute(
            "INSERT INTO events(at,kind,name,ip,peer,port,detail) VALUES(?,?,?,?,?,?,?)",
            (
                time.time(),
                kind,
                name[:128],
                ctx["ip"],
                ctx["peer"],
                ctx["port"],
                detail[:256],
            ),
        ).lastrowid

    def current(self):
        with self.db() as db:
            return self.policy(db)

    def context(self, request):
        with self.db() as db:
            p = self.policy(db)
            from ..ingress import current
            from .source import ingress_client
            cfg = current()
            peer, ip, trusted = source(request, () if cfg else p["proxies"])
            if request.get("am_verified_peer"):
                ip = request["am_verified_peer"]
            local = request.transport.get_extra_info("sockname")
            if peer == '127.0.0.1' and request.headers.get('X-AM-Gateway'):
                from .relay import accept
                ip = accept(self, request, local[1])
            ctx = dict(
                ip=ip,
                peer=peer,
                port=local[1],
                trusted=trusted,
                secure=request.secure
                or (trusted and request.headers.getall("X-Forwarded-Proto", []) == ["https"]),
            )
            if cfg:
                port = local[1]
                if request.get('am_signed_device'):
                    from .enrollment import resolve
                    resolve(db, cfg, ctx, request['am_signed_device'])
                if peer == cfg.proxy:
                    try:
                        ip = ingress_client(request, cfg, peer, local)
                    except ValueError:
                        raise Denied('invalid_ingress') from None
                    ctx.update(ip=ip, trusted=True, secure=True)
                    if cfg.passkeys and port != 8191:
                        from .source import device_fingerprint
                        from .enrollment import resolve
                        resolve(db, cfg, ctx, device_fingerprint(request, cfg))
                        ctx['origin'] = cfg.origin(port)
                    if request.headers.get('Authorization', '').startswith('Bearer am_live_'):
                        raise Denied('gateway_required')
                    if request.path == '/am/api-request':
                        raise Denied('application_portal_required')
                elif port in (cfg.admin, cfg.gateway):
                    if not request.secure:
                        raise Denied('https_required')
                elif peer != '127.0.0.1' or not (request.get('am_gateway') or request.get('am_gateway_application')
                                                  or request.get('am_internal_transport')):
                    raise Denied('https_required')
                if port in range(8180, 8188):
                    ctx['device_prefix'] = '__Host-editor-'
                    request.setdefault('am_cookie', f'__Host-am_web_{port}')
            if request.get('am_gateway_application'):
                ctx.update(secure=True, gateway_application=True)
            request["security"] = ctx
            if p["strict_access"] and not request.get("am_gateway") and not ctx["secure"] and not request.get("am_verified_peer") and not request.get("am_internal_transport"):
                raise Denied("https_required")
            self.check_ip(db, ctx, p)
            return ctx

    @staticmethod
    def check_ip(db, ctx, p):
        ip = ctx["ip"]
        if matches(ip, p["deny"]) or (p["allow"] and not matches(ip, p["allow"])):
            raise Denied("source_denied")

    def check_user(self, db, ctx, uid, admin):
        self.check_ip(db, ctx, self.policy(db))
        p = self.policy(db, uid)
        self.check_ip(db, ctx, p)
        if p["disabled"] or (p["mode"] == "emergency" and not admin):
            raise Denied("account_restricted")
        return p

    def attempt(self, ctx, name):
        if not isinstance(name, str) or not 0 < len(name) <= 128:
            raise Denied("invalid_login", 400)
        now, ip = time.time(), ctx["ip"]
        with self.db(True) as db:
            p = self.policy(db)
            if db.execute(
                "SELECT 1 FROM bans WHERE ip=? AND until>?", (ip, now)
            ).fetchone():
                raise Denied("login_cooldown", 429)
            failures, recent, names = db.execute(
                """SELECT count(*),sum(at>?),count(DISTINCT CASE WHEN at>? THEN name END)
                FROM events WHERE ip=? AND at>? AND kind IN ('attempt','failure')""",
                (now - 60, now - 300, ip, now - 600),
            ).fetchone()
            account = db.execute(
                "SELECT count(*) FROM events WHERE name=? AND at>? AND kind IN ('attempt','failure')",
                (name, now - 600),
            ).fetchone()[0]
            reason = (
                "multi_account"
                if names >= p["accounts"]
                else "login_ban"
                if failures >= p["failures"]
                else "cooldown"
                if (recent or 0) >= p["cooldown"]
                else "account_cooldown"
                if account >= p["account_failures"]
                else ""
            )
            if reason:
                self.log(db, ctx, reason, name)
                if reason != "account_cooldown":
                    db.execute(
                        "INSERT OR REPLACE INTO bans VALUES(?,?)",
                        (
                            ip,
                            now
                            + (60 if reason == "cooldown" else 60 * p["ban_minutes"]),
                        ),
                    )
            else:
                return self.log(db, ctx, "attempt", name)
        raise Denied(reason, 429)

    def outcome(self, attempt, kind):
        with self.db(True) as db:
            db.execute(
                "UPDATE events SET kind=? WHERE id=? AND kind='attempt'",
                (kind, attempt),
            )
