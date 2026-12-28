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


def test_approval(tmp_path):
    store = Store(tmp_path / "users")
    with store.db(True) as db:
        db.execute("INSERT INTO policy VALUES(?,?,1)", ("", '{"mode":"enforce"}'))

    def login(cookies):
        return store.issue(
            ctx, "u", "name", False, cookies, "Windows Chrome/1", "session", 3600
        )

    r = login({})
    assert r["pending"]
    with store.db(True) as db:
        store.decide(db, "admin", r["id"], "approve")
    old = {r["key"]: r["credential"]}
    new = login(old)
    cookies = {new["key"]: new["credential"]}
    assert cookies != old
    with pytest.raises(Denied):
        store.validate(ctx, "u", False, old, "session")
    for port in range(8180, 8188):
        Store(tmp_path / "users").validate(
            dict(ctx, port=port), "u", False, cookies, "session"
        )
    with store.db(True) as db:
        store.decide(db, "admin", r["id"], "revoke")
    with pytest.raises(Denied):
        store.validate(ctx, "u", False, cookies, "session")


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
