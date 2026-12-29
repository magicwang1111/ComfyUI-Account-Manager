"""Run explicitly with pytest and local Edge. Temporary TLS, fixture administrator and virtual authenticator."""
import hashlib
import json
import secrets
import ssl
import time
from pathlib import Path

import pyotp
import pytest
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright

from monitor.auth import read_accounts
from monitor.security import Store, Denied
from monitor.security import admin, enrollment
from test_api_keys import tls_pair
from test_security_http import application, prepare


@pytest.mark.asyncio
async def test_browser_registration(tmp_path,monkeypatch):
    path,_,store,_ = prepare(tmp_path)
    app,auth = application(path,secrets.token_hex(32),8180)
    tls,_,_,fp = tls_pair(tmp_path)
    tls.verify_mode = ssl.CERT_REQUIRED
    server = TestServer(app)
    await server.start_server(ssl=tls)
    origin = f'https://localhost:{server.port}'
    # This test terminates mTLS directly in aiohttp. The separate Linux test covers Nginx.
    def context(self,request):
        cert = request.transport.get_extra_info('ssl_object').getpeercert(binary_form=True)
        if hashlib.sha256(cert).hexdigest() != fp or request.host != origin[8:]:
            raise Denied('device_unapproved')
        request['am_cookie'] = '__Host-am_web_8180'
        return dict(origin=origin,certificate=fp,asset='WIN-01',port=8180,secure=True,
                    ip='127.0.0.1',peer='127.0.0.1',device_prefix='__Host-editor-')
    monkeypatch.setattr(Store,'context',context)
    otp = pyotp.TOTP(pyotp.random_base32())
    review = dict(ip='127.0.0.1',peer='127.0.0.1',port=8444,secure=True,inventory={fp:'WIN-01'})
    with store.db(True) as db:
        db.execute("INSERT INTO sessions(id,uid,admin,until) VALUES('sid','reviewer',1,?)",(time.time()+300,))
        db.execute("INSERT INTO factors VALUES('reviewer',?,?,?,-1)",(store.seal('reviewer',otp.secret),time.time(),time.time()))
    async def console(route):
        request = route.request
        if '/api/security' in request.url:
            accounts = read_accounts(path)
            accounts['reviewer'] = dict(admin=True,username='reviewer')
            if request.method == 'GET':
                data = admin.report(store,accounts)
                data.update(single_admin=enrollment.sole_admin(accounts,'reviewer'),enrollments=enrollment.listing(store),managed_gateway=True,issuance_disabled=True)
            else:
                data = admin.action(store,accounts,review,'reviewer','sid',request.post_data_json)
            return await route.fulfill(json=data,status=data.get('status',200))
        name = request.url.rsplit('/',1)[-1] or 'security.html'
        if name not in ('security.html','security.js','security.css'):
            return await route.abort()
        await route.fulfill(path=Path(__file__).parents[1]/'monitor/static'/name)
    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel='msedge')
            pair = tmp_path/'pair.pem'
            session = await browser.new_context(ignore_https_errors=True,client_certificates=[
                {'origin':origin,'certPath':str(pair),'keyPath':str(pair)}])
            page = await session.new_page()
            page.set_default_timeout(6000)
            cdp = await session.new_cdp_session(page)
            await cdp.send('WebAuthn.enable')
            await cdp.send('WebAuthn.addVirtualAuthenticator',{'options':dict(protocol='ctap2',
                transport='internal',hasResidentKey=True,hasUserVerification=True,isUserVerified=True,
                automaticPresenceSimulation=True)})
            await page.goto(origin+'/login')
            assert not await page.locator('[type=password]').count()
            await page.fill('#employee','Test Employee')
            await page.fill('#username','staff_one')
            await page.get_by_text('提交注册申请').click()
            await page.get_by_text('等待管理员审批').wait_for()
            assert not auth.users_db.get_user('staff_one')[0]
            manager = await browser.new_page()
            manager.set_default_timeout(5000)
            await manager.route('**/*',console)
            offset = 0
            async def confirm(dialog):
                if dialog.type == 'prompt':
                    await dialog.accept(otp.at(time.time()+offset))
                else:
                    await dialog.accept()
            manager.on('dialog',confirm)
            await manager.goto('https://localhost:8444/')
            await manager.get_by_role('button',name='批准',exact=True).click()
            await manager.get_by_text('待绑定',exact=True).wait_for()
            await page.get_by_text('刷新审批状态').click()
            await page.get_by_text('创建本机通行密钥').click()
            await page.get_by_text('使用本机身份登录').click()
            await page.locator('.mfa-code').wait_for()
            assert not await page.locator('[type=checkbox]').count()
            assert not any(c['name']=='__Host-am_web_8180' for c in await session.cookies())
            totp = pyotp.TOTP(await page.locator('details code').text_content())
            await page.fill('.mfa-code',totp.now())
            await page.get_by_text('我已保存，继续').click()
            await page.wait_for_url(origin+'/')
            uid,record = auth.users_db.get_user('staff_one')
            assert uid and 'password' not in record and uid in await page.locator('body').inner_text()
            await page.goto(origin+'/login')
            await page.get_by_text('使用本机身份登录').click()
            await page.get_by_text('两步身份验证').wait_for()
            await page.fill('.mfa-code',totp.at(time.time()+30))
            await page.wait_for_url(origin+'/')
            assert uid in await page.locator('body').inner_text()
            # Advance only the synthetic authenticator clock, leaving browser TLS unchanged.
            from types import SimpleNamespace
            from monitor.security import mfa
            monkeypatch.setattr(mfa,'time',SimpleNamespace(time=lambda:time.time()+offset))
            offset = 60
            await manager.reload()
            await manager.get_by_text('单管理员模式',exact=False).wait_for()
            await manager.get_by_text('重置登录凭据',exact=True).click()
            await manager.get_by_text('已重置',exact=True).wait_for()
            await session.clear_cookies()
            await page.goto(origin+'/login')
            await page.fill('#employee','Test Employee')
            await page.fill('#username','staff_one')
            await page.get_by_text('提交注册申请').click()
            await page.get_by_text('等待管理员审批').wait_for()
            offset = 90
            await manager.reload()
            await manager.get_by_role('button',name='批准',exact=True).click()
            await manager.get_by_text('待绑定',exact=True).wait_for()
            await page.get_by_text('刷新审批状态').click()
            await page.fill('#rebind-code',totp.at(time.time()+offset))
            await page.get_by_text('验证并重新绑定').click()
            await page.get_by_text('使用本机身份登录').click()
            await page.get_by_text('两步身份验证').wait_for()
            offset = 120
            await page.fill('.mfa-code',totp.at(time.time()+offset))
            await page.wait_for_url(origin+'/')
            assert uid in await page.locator('body').inner_text()
            await browser.close()
    finally:
        await server.close()
