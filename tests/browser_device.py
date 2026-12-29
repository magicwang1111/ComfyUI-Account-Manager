"""Real Edge with an ephemeral mTLS device certificate. No virtual WebAuthn authenticator."""
import hashlib
import os
import secrets
import ssl
import time
from pathlib import Path
from types import SimpleNamespace

import pyotp
import pytest
from aiohttp.test_utils import TestServer
from cryptography.hazmat.primitives import serialization as ser
from playwright.async_api import async_playwright

from monitor.security import Store, enrollment, mfa
from monitor.security.admin import write_policy
from monitor.security.device_registration import request_device, collect
from test_api_keys import tls_pair
from test_device_registration import device, issuer
from test_security_http import application, prepare


async def guide_shot(page, name):
    # Match the demo Windows form's asset number in the printed training guide.
    if name in ('bind', 'login'):
        await page.locator('form p').first.evaluate(
            "p=>p.textContent=p.textContent.replace(/WIN-[A-F0-9]{10}/,'WIN-A2B710F085')")
    await page.locator('.container').screenshot(path=Path(os.environ['AM_GUIDE_SHOTS'])/f'{name}.png')


@pytest.mark.asyncio
@pytest.mark.parametrize('strict', [False, True])
async def test_registered_device(tmp_path, monkeypatch, strict):
    path, _, store, _ = prepare(tmp_path)
    if strict:
        with store.db(True) as db:
            write_policy(db, '', {'strict_access': True})
    app, auth = application(path, secrets.token_hex(32), 8180)
    ca, signer = issuer()
    tls, _, _, _ = tls_pair(tmp_path)
    tls.verify_mode = ssl.CERT_REQUIRED
    tls.load_verify_locations(cadata=ca.public_bytes(ser.Encoding.PEM).decode())
    server = TestServer(app)
    await server.start_server(ssl=tls)
    origin = f'https://localhost:{server.port}'
    review = dict(secure=True, port=8444, peer='127.0.0.1', ip='127.0.0.1', inventory={}, device_registration=True)

    def context(self, request):
        ctx = dict(review, origin=origin, port=8180, device_prefix='__Host-editor-')
        cert = request.transport.get_extra_info('ssl_object').getpeercert(binary_form=True)
        with self.db() as db:
            enrollment.resolve(db, SimpleNamespace(devices={}, device_registration=True), ctx, hashlib.sha256(cert).hexdigest())
        request['am_cookie'] = '__Host-am_web_8180'
        return ctx

    monkeypatch.setattr(Store, 'context', context)
    monkeypatch.setattr(mfa, 'time', SimpleNamespace(time=lambda: time.time()+offset))
    offset = 0
    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel='msedge')
            for attempt in range(2):
                key, body = device()
                req = request_device(store, auth.users_db.load_users(), review, body)
                with store.db(True) as db:
                    enrollment.decide(store, db, review, 'admin', req['id'], 'passkey_approve', single_admin=True)
                pem = collect(store, review, body, ca, signer)['certificate']
                session = await browser.new_context(ignore_https_errors=True, locale='zh-CN', device_scale_factor=2,
                    viewport=dict(width=1200,height=1100), client_certificates=[dict(origin=origin, cert=pem.encode(),
                    key=key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption()))])
                page = await session.new_page()
                page.set_default_timeout(6000)
                await page.goto(origin+'/login')
                await page.locator('.mfa-code').wait_for()
                assert not await page.locator('[type=password]').count()
                assert req['asset'] in await page.locator('body').inner_text()
                if not attempt:
                    assert not auth.users_db.get_user('staff_one')[0]
                    otp = pyotp.TOTP(await page.locator('details code').text_content())
                    if os.getenv('AM_GUIDE_SHOTS'):
                        await page.locator('details code').evaluate("e=>e.textContent=''")
                        await page.locator('canvas').evaluate("""e=>{const c=e.getContext('2d');c.fillStyle='#e4ecf3';
                            c.fillRect(0,0,e.width,e.height);c.fillStyle='#304452';c.textAlign='center';
                            c.font='bold 16px Microsoft YaHei';c.fillText('二维码已隐藏',e.width/2,e.height/2)}""")
                        await guide_shot(page, 'bind')
                else:
                    assert not await page.locator('canvas').count()
                await page.fill('.mfa-code', otp.at(time.time()+offset))
                if strict:
                    await page.get_by_text('等待浏览器审批').wait_for()
                    with store.db() as db:
                        browser_id = db.execute("SELECT id FROM devices WHERE state='pending'").fetchone()[0]
                        assert not db.execute('SELECT 1 FROM sessions').fetchone()
                    assert browser_id in await page.locator('body').inner_text()
                    if os.getenv('AM_GUIDE_SHOTS') and not attempt:
                        await guide_shot(page, 'browser')
                    with store.db(True) as db:
                        store.decide(db, 'admin', browser_id, 'approve')
                    await page.get_by_text('重新登录').click()
                    await page.get_by_text('两步身份验证').wait_for()
                    offset += 30
                    await page.fill('.mfa-code', otp.at(time.time()+offset))
                await page.wait_for_url(origin+'/')
                uid = auth.users_db.get_user('staff_one')[0]
                assert uid in await page.locator('body').inner_text()
                await page.goto(origin+'/login')
                await page.get_by_text('两步身份验证').wait_for()
                if os.getenv('AM_GUIDE_SHOTS') and not attempt:
                    await guide_shot(page, 'login')
                offset += 30
                await page.fill('.mfa-code', otp.at(time.time()+offset))
                await page.wait_for_url(origin+'/')
                with store.db(True) as db:
                    enrollment.decide(store, db, review, 'admin', req['id'], 'passkey_reset')
                assert (await page.goto(origin+'/')).status == 403
                offset += 30
                await session.close()
            await browser.close()
    finally:
        await server.close()
