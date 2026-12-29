"""Isolated loopback apps. No production modules, users, providers or scheduler files."""

import asyncio
import json
from pathlib import Path
import secrets
from types import SimpleNamespace

from aiohttp import web, ClientSession, CookieJar, WSMsgType
from aiohttp.test_utils import TestServer
import bcrypt
import pyotp
import pytest

from monitor.security import Store
from monitor.security.http import PUBLIC, ingress, authenticated, authenticate, services
from monitor.security.traffic import audit
from resource_test_support import module
from test_port_upload import auth_module

ROOT = Path(__file__).resolve().parents[1]
Users = module("utils.users_db", "utils/users_db.py").UsersDB
Sanitizer = module("utils.sanitizer", "utils/sanitizer.py").Sanitizer


def application(users_file, key, port, signer=None, editor=None):
    store = Store(users_file)
    users = Users(users_file)
    access = SimpleNamespace(
        sync_comfy_users=lambda: None, set_current_user_id=lambda *a: None
    )
    auth = auth_module.JWTAuth(
        users, access, SimpleNamespace(error=lambda msg: None), key
    )
    auth.guard = authenticated(store, users)
    app = web.Application(
        middlewares=[
            ingress(store, signer=signer, local_delegation=auth.local_delegation),
            Sanitizer().create_sanitizer_middleware(),
            auth.create_jwt_middleware(public=PUBLIC),
        ]
    )
    services(app, store, port, auth)

    async def login(request):
        data = request["_sanitized_data"]
        return await authenticate(
            store, users, auth, request, data.get("username"), data.get("password"), 60
        )

    async def echo(request):
        return web.json_response({"user": request["user_id"]})

    async def socket(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        if editor:
            editor.sockets['test'] = ws
            await ws.send_str('ready')
        try:
            await ws.receive()
        finally:
            if editor:
                editor.sockets.pop('test', None)
        return ws

    async def page(request):
        name = 'passkey.html' if request['security'].get('certificate') else 'login.html'
        return web.FileResponse(ROOT / 'account-manager-web' / name)

    async def script(request):
        return web.FileResponse(ROOT / "monitor/static/login.js")

    app.router.add_get("/login", page)
    app.router.add_get("/am/security/login.js", script)
    app.router.add_static("/account-manager/", ROOT / "account-manager-web")
    app.router.add_post("/login", login)
    app.router.add_get("/ws", socket)
    for route in (
        "/",
        "/view",
        "/history/{id}",
        "/api/jobs",
        "/api/jobs/{id}",
        "/am/uploads/limits",
    ):
        app.router.add_get(route, echo)
    for route in ("/prompt", "/am/api/prompt", "/upload/image"):
        app.router.add_post(route, echo)
    return app, auth


def prepare(root):
    f = root / "users.json"
    password = "  &<>()-=`" + secrets.token_hex(12) + "  "
    f.write_text(
        json.dumps(
            {
                "u": {
                    "username": "alice",
                    "password": bcrypt.hashpw(
                        password.encode(), bcrypt.gensalt(4)
                    ).decode(),
                }
            }
        )
    )
    store = Store(f)
    store.provision()
    with store.db(True) as db:
        invite = store.invite(db, "u")
    return f, password, store, invite


@pytest.mark.asyncio
async def test_eight_apps(tmp_path):
    f, password, store, invite = prepare(tmp_path)
    key = secrets.token_urlsafe(48)
    servers = []
    try:
        for port in range(8180, 8188):
            app, auth = application(f, key, port)
            server = TestServer(app)
            await server.start_server()
            servers.append(server)
        async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as client:

            async def post(i, **kwargs):
                return await client.post(
                    servers[i].make_url("/login"), data=dict(username="alice", **kwargs)
                )

            start = await post(0, password=password)
            assert start.status == 202 and not start.cookies
            data = await start.json()
            assert "jwt_token" not in data
            for route in ("/api/jobs", "/view", "/history/a", "/am/uploads/limits"):
                assert (await client.get(servers[0].make_url(route))).status == 401
            legacy = auth.create_access_token(dict(id="u", username="alice"))
            assert (
                await client.get(
                    servers[0].make_url("/"), cookies={"jwt_token": legacy}
                )
            ).status == 401
            page = await client.get(
                servers[0].make_url("/"),
                cookies={"jwt_token": legacy},
                headers={"Accept": "text/html"},
                allow_redirects=False,
            )
            assert page.status == 302 and page.headers["Location"] == "/login"
            assert page.cookies["jwt_token"]["max-age"] == "0"
            binding = await post(1, challenge=data["challenge"], code=invite)
            assert binding.status == 202 and not binding.cookies
            data = await binding.json()
            final = await post(
                2,
                challenge=data["challenge"],
                code=pyotp.TOTP(data["secret"]).now(),
                remember="1",
            )
            assert (
                final.status == 200
                and final.cookies["jwt_token"]["httponly"]
                and "jwt_token" not in await final.json()
            )
            for s in servers:
                assert (await client.get(s.make_url("/"))).status == 200
                assert (await client.post(s.make_url("/am/api/prompt"))).status == 403
            ws = await client.ws_connect(servers[0].make_url("/ws"))
            with store.db(True) as db:
                assert (
                    db.execute("SELECT count(DISTINCT port) FROM routes").fetchone()[0]
                    == 8
                )
                store.clear_user(db, "u")
            for s in servers:
                assert (await client.get(s.make_url("/"))).status == 401
            assert (await asyncio.wait_for(ws.receive(), 6)).type in (
                WSMsgType.CLOSED,
                WSMsgType.CLOSE,
                WSMsgType.ERROR,
            )
            audit(store)
            for log in (store.root / "security-audit").glob("*.jsonl"):
                assert all(
                    value not in log.read_text(encoding="utf8")
                    for value in (password, invite, data["secret"], legacy)
                )
    finally:
        for server in servers:
            await server.close()


def test_audit_waits_for_outcome(tmp_path):
    store = Store(tmp_path / "users.json")
    ctx = dict(ip="127.0.0.1", peer="127.0.0.1", port=8180)
    with store.db(True) as db:
        first = store.log(db, ctx, "attempt")
        store.log(db, ctx, "login")
    audit(store)
    store.outcome(first, "failure")
    audit(store)
    audit(store)
    rows = [
        json.loads(line)["kind"]
        for file in (store.root / "security-audit").glob("*.jsonl")
        for line in file.read_text().splitlines()
    ]
    assert rows == ["failure", "login"]


@pytest.mark.asyncio
async def test_strict_internal_transport(tmp_path):
    from monitor.security.admin import write_policy
    f, _, store, _ = prepare(tmp_path)
    with store.db(True) as db:
        write_policy(db, '', {'strict_access': True})
    app, auth = application(f, secrets.token_hex(32), 8180)
    server = TestServer(app)
    await server.start_server()
    seen = []

    async def authorize(request, claims):
        seen.append(claims['am_task'])
        if request.path != '/view':
            raise web.HTTPForbidden()

    auth.task_sessions = SimpleNamespace(authorize=authorize)
    try:
        async with ClientSession() as client:
            async def get(path, **kwargs):
                jwt = auth.create_access_token(dict(id='u', username='alice', **kwargs))
                return await client.get(server.make_url(path), headers={'Authorization': 'Bearer ' + jwt})
            assert (await get('/view')).status == 403
            assert (await get('/view', am_task='parent')).status == 200
            assert (await get('/api/jobs', am_task='parent')).status == 403
            assert seen == ['parent', 'parent']
    finally:
        await server.close()
