import ssl
import time
from types import SimpleNamespace
import pyotp
import pytest
from aiohttp.test_utils import TestServer
from cryptography.hazmat.primitives import serialization as ser
from playwright.async_api import async_playwright
from monitor.staff_114 import Staff, application
from monitor.security import enrollment, mfa
from monitor.security.admin import write_policy
from monitor.security.device_registration import request_device, collect
from test_api_keys import tls_pair
from test_device_registration import device, issuer
from test_security_http import prepare


@pytest.mark.asyncio
async def test_portal(tmp_path, monkeypatch):
    path, _, store, _ = prepare(tmp_path)
    auth = Staff(path)
    ca, signer = issuer()
    tls, _, _, _ = tls_pair(tmp_path)
    tls.load_verify_locations(cadata=ca.public_bytes(ser.Encoding.PEM).decode())
    ctx = dict(secure=True, port=8191, peer='127.0.0.1', ip='127.0.0.1', inventory={}, device_registration=True)
    key, body = device()
    req = request_device(store, auth.users_db.load_users(), ctx, body)
    with store.db(True) as db:
        write_policy(db, '', {'strict_access': True})
        enrollment.decide(store, db, ctx, 'admin', req['id'], 'passkey_approve')
    pem = collect(store, ctx, body, ca, signer)['certificate']
    from aiohttp.test_utils import unused_port
    port = unused_port()
    server = TestServer(application(auth, f'127.0.0.1:{port}', ['127.0.0.1/32']), port=port)
    await server.start_server(ssl=tls)
    origin = f'https://127.0.0.1:{port}'
    offset = 0
    monkeypatch.setattr(mfa, 'time', SimpleNamespace(time=lambda: time.time()+offset))
    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel='msedge')
            from aiohttp import ClientSession
            async with ClientSession() as blank:
                assert (await blank.get(origin+'/',ssl=False)).status == 403
            page = await browser.new_page(ignore_https_errors=True, client_certificates=[dict(origin=origin, cert=pem.encode(),
                key=key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption()))])
            page.set_default_timeout(6000)
            await page.goto(origin+'/')
            otp = pyotp.TOTP(await page.locator('details code').text_content())
            await page.fill('.mfa-code', otp.now())
            await page.wait_for_url(origin+'/')
            await page.get_by_text('设备已绑定，登录成功').wait_for()
            with store.db() as db:
                assert not db.execute("SELECT 1 FROM devices WHERE state='pending'").fetchone()
            await page.context.clear_cookies()
            await page.goto(origin+'/')
            await page.get_by_text('两步身份验证').wait_for()
            offset += 30
            await page.fill('.mfa-code', otp.at(time.time()+offset))
            await page.wait_for_url(origin+'/')
            await page.get_by_text('设备已绑定，登录成功').wait_for()
            with store.db(True) as db:
                enrollment.decide(store, db, ctx, 'admin', req['id'], 'passkey_reset')
            assert (await page.reload()).status == 403
            await browser.close()
    finally:
        await server.close()
