import pytest
from aiohttp.test_utils import make_mocked_request
from monitor.security import Store, Denied, source


def test_peer():
    req = make_mocked_request(
        "GET", "/", headers={"X-Forwarded-For": "192.0.2.1, 192.0.2.2"}
    )
    req.transport.get_extra_info.side_effect = lambda key: ("::ffff:127.0.0.1", 1)
    assert source(req) == ("127.0.0.1", "127.0.0.1", False)
    assert source(req, ["127.0.0.1"]) == ("127.0.0.1", "192.0.2.2", True)


ctx = dict(ip="127.0.0.1", peer="127.0.0.1", port=8180)


def test_shared(tmp_path):
    for i in range(4):
        store = Store(tmp_path / "users")
        store.outcome(store.attempt(dict(ctx, port=8180 + i), str(i)), "failure")
    with pytest.raises(Denied, match="multi_account"):
        store.attempt(ctx, "next")
    with pytest.raises(Denied, match="login_cooldown"):
        Store(tmp_path / "users").attempt(ctx, "next")
    store.file.rename(tmp_path / "offline")
    with pytest.raises(OSError):
        Store(tmp_path / "users").initialize()


def test_memory(tmp_path):
    from test_mfa import enroll, record

    store = Store(tmp_path / "users")
    otp, codes = enroll(store)

    def login(cookies, sid, token="", code=""):
        return store.issue(
            ctx,
            "u",
            record,
            cookies,
            "Windows Chrome/1",
            sid,
            3600,
            "web",
            token,
            code,
            True,
        )

    first = login({}, "1")
    result = login({}, "1", first["challenge"], codes.pop())
    cookies = {result["key"]: result["credential"]}
    assert "credential" in login(cookies, "2")
    for port in range(8180, 8188):
        Store(tmp_path / "users").validate(
            dict(ctx, port=port), "u", False, cookies, "2", False, record
        )
    with store.db(True) as db:
        device = db.execute("SELECT id FROM devices").fetchone()[0]
        store.decide(db, "admin", device, "revoke")
    with pytest.raises(Denied):
        store.validate(ctx, "u", False, cookies, "2", False, record)
    assert login(cookies, "3")["stage"] == "verify"


@pytest.mark.asyncio
async def test_center(tmp_path):
    from test_monitor_http import client_for, signin

    client, state, _, password = await client_for(tmp_path)
    headers = {"Origin": state.config.origin}
    try:
        assert (await client.get("/api/security")).status == 401
        assert (await signin(client, state, password)).status == 200
        data = await (await client.get("/api/security")).json()
        assert "password" not in str(data) and data["sessions"]
        payload = dict(
            action="policy", uid="b", version=0, changes={"allow": ["192.0.2.0/24"]}
        )
        assert (
            await client.post("/api/security", json=payload, headers=headers)
        ).status == 200
        assert (
            await client.post("/api/security", json=payload, headers=headers)
        ).status == 409
        assert (
            await client.post(
                "/api/security", json={"action": "logout_all"}, headers=headers
            )
        ).status == 200
        assert (await client.get("/api/security")).status == 401
    finally:
        await client.close()


@pytest.mark.parametrize("remember", [True, False])
def test_single_browser_takeover(tmp_path, remember):
    from test_mfa import enroll, record

    store = Store(tmp_path / "users")
    otp, codes = enroll(store)

    def login(sid, cookies, token="", code="", save=True):
        return store.issue(
            ctx, "u", record, cookies, "Chrome/1", sid, 3600, "web", token, code, save
        )

    old = login("one", {}, login("one", {})["challenge"], codes.pop())
    cookies = {old["key"]: old["credential"]}
    pending = login("two", {})["challenge"]
    assert login("two", {}, pending, "invalid")["status"] == 403
    store.validate(ctx, "u", False, cookies, "one", False, record)
    new = login("two", {}, pending, codes.pop(), remember)
    with pytest.raises(Denied):
        Store(tmp_path / "users").validate(
            ctx, "u", False, cookies, "one", False, record
        )
    assert login("three", cookies)["stage"] == "verify"
    store.validate(
        ctx, "u", False, {new["key"]: new["credential"]}, "two", False, record
    )
    with store.db() as db:
        assert db.execute("SELECT count(*) FROM sessions").fetchone()[0] == 1
        assert db.execute(
            "SELECT count(*) FROM devices WHERE state='active'"
        ).fetchone()[0] == int(remember)


def test_admin_parallel_sessions(tmp_path):
    from test_mfa import enroll, record

    store = Store(tmp_path / "users")
    _, codes = enroll(store)
    admin = dict(record, admin=True)
    sessions = []
    for sid, purpose, port in [("a", "monitor", 8191), ("b", "web", 8181), ("c", "web", 8182)]:
        source = dict(ctx, port=port)
        args = (source, "u", admin, {}, "Chrome", sid, 3600, purpose)
        challenge = store.issue(*args)
        assert challenge["stage"] == "verify"
        result = store.issue(*args, challenge["challenge"], codes.pop(), True)
        assert result["credential"] is None
        sessions.append((source, sid))
    for source, sid in sessions:
        Store(tmp_path / "users").validate(source, "u", True, {}, sid, False, admin)
