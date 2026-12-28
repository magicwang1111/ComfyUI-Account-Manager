import concurrent.futures
import time
import pyotp
import pytest
from monitor.security import Store, Denied
from monitor.security.mfa import qr

ctx = dict(ip="127.0.0.1", peer="127.0.0.1", port=8180)
record = {"username": "sample", "password": "dummy"}


def challenge(store, token="", code=""):
    with store.db(True) as db:
        return store.challenge(
            db, ctx, "u", record, "web", store.policy(db), token, code
        )


def enroll(store):
    store.provision()
    with store.db(True) as db:
        invite = store.invite(db, "u")
    first = challenge(store)
    assert first["stage"] == "invite" and "secret" not in first
    second = challenge(store, first["challenge"], invite)
    assert len(qr(second["secret"], "sample")) > 20
    with pytest.raises(Denied):
        challenge(store, first["challenge"], invite)
    otp = pyotp.TOTP(second["secret"])
    result = challenge(store, second["challenge"], otp.now())
    assert len(result["recovery"]) == 10
    with store.db() as db:
        assert (
            second["secret"].encode()
            not in db.execute("SELECT secret FROM factors").fetchone()[0]
        )
    return otp, result["recovery"]


def test_atomic(tmp_path):
    store = Store(tmp_path / "accounts")
    otp, codes = enroll(store)
    code = otp.at(time.time() + 30)
    challenges = [challenge(store)["challenge"] for _ in range(8)]

    def use(token):
        try:
            return challenge(Store(tmp_path / "accounts"), token, code) == {}
        except Denied:
            return False

    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(use, challenges)) == 1


def test_recover(tmp_path):
    store = Store(tmp_path / "accounts")
    otp, codes = enroll(store)
    assert challenge(store, challenge(store)["challenge"], codes[0]) == {}
    token = challenge(store)["challenge"]
    for _ in range(5):
        r = challenge(store, token, codes[0])
    assert r["status"] == 429
    with pytest.raises(Denied):
        challenge(store)


@pytest.mark.asyncio
async def test_admin_enrollment_requires_fresh_code(tmp_path):
    from test_monitor_http import client_for, signin

    client, state, _, password = await client_for(tmp_path)
    try:
        assert (await signin(client, state, password)).status == 200

        async def change(**data):
            return await client.post(
                "/api/security", json=data, headers={"Origin": state.config.origin}
            )

        assert (await change(action="invite", uid="b")).status == 403
        code = state.test_otp.at(time.time() + 30)
        response = await change(action="invite", uid="b", otp=code)
        assert response.status == 200
        invite = (await response.json())["invite"]
        assert (await change(action="reset", uid="b", otp=code)).status == 403
        report = await (await client.get("/api/security")).text()
        assert invite not in report and state.test_otp.secret not in report
    finally:
        await client.close()


@pytest.mark.parametrize("admin", [True, False])
def test_first_scan_and_protected_reset(tmp_path, admin):
    from monitor.security.admin import write_policy

    store = Store(tmp_path / "accounts")
    store.provision()

    def login(token="", code=""):
        with store.db(True) as db:
            return store.challenge(
                db,
                ctx,
                "u",
                dict(record, admin=admin),
                "monitor" if admin else "web",
                store.policy(db),
                token,
                code,
            )

    first = login()
    assert first["stage"] == "bind"
    with store.db(True) as db:
        write_policy(db, "", dict(self_enroll=False))
    with pytest.raises(Denied):
        login(first["challenge"], pyotp.TOTP(first["secret"]).now())
    assert login()["stage"] == "invite"
    with store.db(True) as db:
        write_policy(db, "", dict(self_enroll=True))
    first = login()
    other = login()
    assert (
        len(login(first["challenge"], pyotp.TOTP(first["secret"]).now())["recovery"])
        == 10
    )
    with pytest.raises(Denied):
        login(other["challenge"], pyotp.TOTP(other["secret"]).now())
    assert login()["stage"] == "verify"
    with store.db(True) as db:
        store.invite(db, "u", reset=True)
        db.execute("DELETE FROM invites")
    assert login()["stage"] == "invite"
