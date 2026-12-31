"""Edge, loopback mTLS, real employee login, optional real canvas frontend, simulated worker and admin session."""
import os
from pathlib import Path
from types import SimpleNamespace
import ssl
import time

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer,unused_port
from cryptography.hazmat.primitives import serialization as ser
from playwright.async_api import async_playwright
import pyotp
import pytest

from monitor import canvas_accounts,canvas_114,canvas_extensions,employee_http
from monitor.security.identity import digest
from monitor import api as monitor_api
from monitor.canvas_tracking import install
from monitor.pool_gateway import PoolTracker
from monitor.security import enrollment, mfa, admin
from monitor.security.device_registration import request_device,collect
from monitor.staff_114 import Staff,application,ROOT
from monitor.store import Store
from test_api_keys import tls_pair
from test_device_registration import device,issuer
from test_security_http import prepare


@pytest.mark.asyncio
@pytest.mark.parametrize('mac_ui',[False,True,'python'])
async def test_employee_browser(tmp_path,monkeypatch,mac_ui):
    users,_,store,_=prepare(tmp_path)
    auth=Staff(users)
    ca,signer=issuer()
    tls,_,server_pem,_=tls_pair(tmp_path)
    tls.load_verify_locations(cadata=ca.public_bytes(ser.Encoding.PEM).decode())
    ctx=dict(secure=True,port=8191,peer='127.0.0.1',ip='127.0.0.1',inventory={},device_registration=True)
    key,body=device()
    if mac_ui=='python':
        body.update(platform='macOS', version='15')
    req=request_device(store,auth.users_db.load_users(),ctx,body)
    manager=pyotp.TOTP(pyotp.random_base32())
    with store.db(True) as db:
        admin.write_policy(db,'',dict(strict_access=True,programmatic_api_enabled=True,employee_submit=True))
        enrollment.decide(store,db,ctx,'admin',req['id'],'passkey_approve')
        db.execute("INSERT INTO sessions VALUES(?,'admin','admin',1,'','127.0.0.1','8191',0,0,?,0)",(digest('adm'),time.time()+600))
        db.execute("INSERT INTO factors VALUES('admin',?,1,1,0)",(store.seal('admin',manager.secret),))
    pem=collect(store,ctx,body,ca,signer)['certificate']
    import hashlib
    monkeypatch.setenv('AM114_VERIFIED_DEVICE_CERTS',hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest())
    private=key.private_bytes(ser.Encoding.PEM,ser.PrivateFormat.PKCS8,ser.NoEncryption())
    cert=tmp_path/'synthetic.pem'
    cert.write_bytes(pem.encode()+private)
    client=ssl.create_default_context(cadata=server_pem.decode())
    client.load_cert_chain(cert)
    # Inert bytes only. Testing authorized delivery, never application execution or signing.
    package=tmp_path/'comfy-am-mac.zip'
    package.write_bytes(b'fixture: no credential or executable')
    monkeypatch.setattr(employee_http,'MAC_PACKAGE',package)
    monkeypatch.setenv('AM114_MAC_SHA256',hashlib.sha256(package.read_bytes()).hexdigest())
    win=tmp_path/'comfy-am.zip'
    win.write_bytes(b'Windows fixture without secrets')
    monkeypatch.setattr(employee_http,'WINDOWS_PACKAGE',win)
    monkeypatch.setenv('AM114_WINDOWS_SHA256',hashlib.sha256(win.read_bytes()).hexdigest())
    platform='mac' if mac_ui else 'windows'
    artifact=package if mac_ui else win
    index=Store(tmp_path/'monitor.sqlite3')
    install(index.path)
    port=unused_port()
    origin=f'https://127.0.0.1:{port}'
    server=TestServer(application(auth,f'127.0.0.1:{port}',['127.0.0.1/32'],'shared',tracking=PoolTracker(index.path,auth)),port=port)
    monkeypatch.setattr(canvas_accounts,'account',lambda *a,**kw:(1,'c'*32))
    old=canvas_114.static
    front=os.getenv('AM_TRIAL_FRONTEND')
    if front:
        static=Path(front).resolve(strict=True)
        assert (static/'index.html').is_file()
        monkeypatch.setattr(canvas_114,'FRONT',static)
        monkeypatch.setattr(canvas_extensions,'FRONT',static)
        monkeypatch.setattr(canvas_extensions,'extension_paths',lambda:[canvas_extensions.MIGRATION,canvas_extensions.UPLOAD])
        dispatch=canvas_114.dispatch
        async def simulate(request,*args,**kwargs):
            if request.path=='/ws':
                ws=web.WebSocketResponse()
                await ws.prepare(request)
                await ws.send_json(dict(type='status',data=dict(sid='trial',status={'exec_info':{'queue_remaining':0}})))
                async for msg in ws:
                    pass
                return ws
            if request.path=='/internal/files/input':
                return web.json_response([])
            if request.path in ('/api/features','/api/i18n','/api/system_stats','/api/object_info','/api/queue','/api/jobs','/api/prompt'):
                return web.json_response({})
            return await dispatch(request,*args,**kwargs)
        monkeypatch.setattr(canvas_114,'dispatch',simulate)
    else:
        monkeypatch.setattr(canvas_114,'static',lambda path:web.Response(content_type='text/html',text=
            '<body><script type="module" src="/extensions/am114/employee.js"></script></body>') if path=='/' else old(path))
    offset=0
    monkeypatch.setattr(mfa,'time',SimpleNamespace(time=lambda:time.time()+offset))
    monkeypatch.setenv('AM_DEVICE_REVIEW','114')
    async def work(fn,*args):
        return fn(*args)
    async def security(request):
        # Supply the isolated upstream admin identity and origin. Run the actual center handler.
        scoped=request.clone(scheme='https',host='172.16.4.114:8191',
                             headers={**request.headers,'Cookie':monitor_api.COOKIE+'=adm'})
        scoped['security']=ctx
        scoped[monitor_api.ADMIN]={'id':'admin'}
        return await admin.center(scoped)
    async def page(request):
        return web.FileResponse(ROOT/'monitor/static'/Path(request.path).name)
    app=web.Application()
    app[monitor_api.STATE]=SimpleNamespace(work=work,security=store,store=index,config=SimpleNamespace(users=users))
    for path in ('/security.html','/static/security.css','/static/security.js'):
        app.router.add_get(path,page)
    app.router.add_route('*','/api/security',security)
    admin_server=TestServer(app)
    await admin_server.start_server()
    await server.start_server(ssl=tls)
    try:
        async with async_playwright() as pw:
            browser=await pw.chromium.launch(channel='msedge')
            captures=os.getenv('AM_GUIDE_SCREENSHOTS')
            staff=await browser.new_page(device_scale_factor=2 if captures else 1,ignore_https_errors=True,client_certificates=[dict(origin=origin,cert=pem.encode(),key=private)])
            async def capture(step):
                if not captures:
                    return
                assert front, 'Guide screenshots require the actual isolated canvas'
                dest=Path(captures)/platform
                dest.mkdir(parents=True,exist_ok=True)
                out=dest/(step+'.png')
                assert not out.exists()
                if step=='apply':
                    await staff.locator('canvas#graph-canvas').wait_for(state='visible')
                    await staff.get_by_role('button',name='申请 API',exact=True).wait_for()
                    viewport=staff.viewport_size
                    await staff.screenshot(path=out,animations='disabled',clip=dict(
                        x=viewport['width']-414,y=viewport['height']-130,width=414,height=130))
                else:
                    # Only the synthetic dialog. Hide all addresses, device IDs and timestamps.
                    panel=staff.locator('dialog[open]').filter(has=staff.get_by_text(
                        {'verify':'谷歌身份验证','copy':'验证成功，最后一步','active':'API 已开通'}[step],exact=True))
                    await panel.wait_for()
                    if step=='verify':
                        await panel.screenshot(path=out,animations='disabled',caret='hide')
                    else:
                        # Crop before the first private row. Preserve the real action and status.
                        box=await panel.bounding_box()
                        first=await panel.locator(':scope > div').first.bounding_box()
                        box['height']=int(first['y']-box['y'])-2
                        assert box['height']>80
                        await staff.screenshot(path=out,animations='disabled',clip=box)
            if mac_ui:
                # Exercise the Mac page copy and one-click path. TLS identity still comes from the fixture.
                await staff.add_init_script("Object.defineProperty(navigator,'platform',{get:()=> 'MacIntel'})")
            staff.set_default_timeout(15000 if front else 6500)
            if front:
                await staff.route('**/*',lambda r:r.continue_() if r.request.url.startswith(origin+'/') else r.abort())
            await staff.goto(origin+'/')
            otp=pyotp.TOTP(await staff.locator('details code').text_content())
            await staff.fill('.mfa-code',otp.now())
            await staff.wait_for_url(origin+'/')
            if front:
                await staff.locator('canvas#graph-canvas').wait_for(state='visible')
            await staff.get_by_role('button',name='API 访问').click()
            await staff.get_by_text('API 未开放').wait_for()
            legacy='/am/employee/mac' if mac_ui else '/am/employee/tool'
            status='path=>fetch(path).then(r=>r.status)'
            assert await staff.evaluate(status,legacy)==403
            panel=await browser.new_page()
            panel.set_default_timeout(6500)
            panel.on('dialog',lambda d:d.accept(manager.at(time.time()+offset)) if d.type=='prompt' else d.accept())
            await panel.goto(str(admin_server.make_url('/security.html')))
            await panel.get_by_role('button',name='API 密钥').click()
            user=panel.locator('tr').filter(has_text=body['username'])
            # The maintenance notice must reach an existing canvas without API eligibility.
            await staff.locator('dialog[open]').get_by_text('关闭',exact=True).click()
            await panel.get_by_text('更新维护，暂停新订单',exact=True).click()
            resume=panel.get_by_text('结束维护，恢复接单',exact=True)
            await resume.wait_for()
            await staff.bring_to_front()
            notice=staff.get_by_text('系统正在更新，请暂时不要提交新订单',exact=True)
            await notice.wait_for(timeout=16000)
            assert await staff.evaluate('''async()=>{
                const r=await fetch('/api/prompt',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
                return [r.status,(await r.json()).error.type];
            }''')==[423,'maintenance_paused']
            await staff.reload()
            await notice.wait_for()
            offset+=30
            await resume.click()
            await panel.get_by_text('更新维护，暂停新订单',exact=True).wait_for()
            await staff.bring_to_front()
            await notice.wait_for(state='detached',timeout=16000)
            with store.db() as db:
                assert [r[0].strip() for r in db.execute(
                    "SELECT detail FROM events WHERE kind='admin_policy' ORDER BY id")]==[
                        'maintenance_pause=True','maintenance_pause=False']
            offset+=30
            await user.get_by_text('允许申请 API').click()
            await user.get_by_text('关闭资格').wait_for()
            downloads=[]
            staff.on('download',lambda item:downloads.append(item))
            await staff.add_init_script("Object.defineProperty(navigator,'clipboard',{value:{writeText:async value=>window.copied=value}})")
            with monkeypatch.context() as absent:
                absent.delenv('AM114_'+platform.upper()+'_SHA256')
                await staff.reload()
                await staff.get_by_role('button',name='API 访问',exact=True).click()
                dialog=staff.locator('dialog[open]')
                await dialog.get_by_text(('Mac' if mac_ui else 'Windows')+' 客户端暂不可用',exact=False).wait_for(timeout=4000)
                assert req['asset'] in await dialog.inner_text() and '证书尾号' in await dialog.inner_text()
                assert not await dialog.get_by_label('谷歌动态验证码').count()
                assert not await dialog.get_by_role('button',name='申请 API',exact=True).count()
            if mac_ui=='python':
                import zipfile
                monkeypatch.delenv('AM114_MAC_SHA256')
                package.unlink()
                with zipfile.ZipFile(win,'w') as archive:
                    for file in ('__main__.py','comfy_am/mac_keychain.py','comfy_am/cli.py'):
                        archive.writestr(file,b'# test only')
                sha=hashlib.sha256(win.read_bytes()).hexdigest()
                monkeypatch.setenv('AM114_MAC_PYTHON_SHA256',sha)
                await staff.reload()
                await capture('apply')
                await staff.get_by_role('button',name='申请 API',exact=True).click()
                await staff.get_by_text('使用 Mac Python 版',exact=False).wait_for()
                await capture('verify')
                await staff.get_by_text('复制设备自检说明',exact=True).click()
                diagnostic=await staff.evaluate('window.copied')
                assert '/am/api/device-check' in diagnostic and '/am/api/client/' not in diagnostic
                assert hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest() in diagnostic
                assert 'am_live_' not in diagnostic and otp.secret not in diagnostic
                async with aiohttp.ClientSession() as probe_session:
                    check=origin+'/am/api/device-check'
                    headers={'X-AM-Install':'1'}
                    for bad in ({},{**headers,'Cookie':'x=1'},{**headers,'Authorization':'invalid'}):
                        assert (await probe_session.get(check,headers=bad,ssl=client)).status==403
                    r=await probe_session.get(check,headers=headers,ssl=client)
                    assert r.status==200 and (await r.json())['asset']==req['asset']
                with store.db() as db:
                    assert not db.execute('select 1 from employee_grants').fetchone()
                offset+=30
                await staff.get_by_label('谷歌动态验证码').fill(otp.at(time.time()+offset))
                await staff.get_by_text('验证并开通').click()
                await capture('copy')
                await staff.get_by_text('复制给 AI 的说明',exact=True).click()
                note=await staff.evaluate('window.copied')
                path='/am/api/client/mac_python'
                assert path in note and sha in note and 'python3 -I -S -B' in note
                assert req['asset'].startswith('MAC-') and '--cert '+req['asset'] in note
                assert hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()[-12:] in note
                assert 'device-check --asset '+req['asset'] in note and '/am/api/device-check' in note
                assert 'find-identity -p ssl-client' in note and 'login.keychain-db' in note
                assert 'find-certificate -a -Z' in note and '不修改信任' in note
                assert all(text not in note for text in ('am_live_',otp.secret,'codesign','/am/api/activate'))
                assert not downloads and not await staff.get_by_text('继续开通',exact=True).is_visible()
                async with aiohttp.ClientSession() as sdk:
                    headers={'X-AM-Install':'1'}
                    assert (await sdk.get(origin+path,ssl=client)).status==403
                    download=await sdk.get(origin+path,ssl=client,headers=headers)
                    assert download.status==200 and await download.read()==win.read_bytes()
                    r=await sdk.post(origin+'/am/api/activate',ssl=client,headers=headers)
                    assert r.status==200
                    auth_header={'Authorization':'Bearer '+(await r.json())['credential']}
                    assert (await sdk.get(origin+'/am/api/me',ssl=client,headers=auth_header)).status==200
                    await staff.get_by_text('API 已开通').wait_for()
                    await capture('active')
                    await staff.get_by_text('验证连接',exact=True).click()
                    await staff.get_by_text('请让本机 AI 执行刚复制',exact=False).wait_for()
                    assert '禁止重新领取' in await staff.evaluate('window.copied')
                    staff.on('dialog',lambda d:d.accept())
                    await staff.get_by_text('撤销当前授权').click()
                    await staff.locator('dialog[open]').get_by_text('申请 API',exact=True).wait_for()
                    assert (await sdk.get(origin+path,ssl=client,headers=headers)).status==403
                    assert (await sdk.get(origin+'/am/api/me',ssl=client,headers=auth_header)).status==401
                await browser.close()
                return
            await staff.reload()
            await capture('apply')
            await staff.get_by_role('button',name='申请 API',exact=True).click()
            if mac_ui:
                await staff.get_by_text('钥匙串',exact=False).wait_for()
            if captures:
                await staff.get_by_label('谷歌动态验证码').fill('000000')
                await capture('verify')
            await staff.get_by_label('谷歌动态验证码').fill('12345')
            await staff.get_by_text('验证并开通').click()
            await staff.get_by_text('请输入六位数字。').wait_for()
            offset+=30
            await staff.get_by_label('谷歌动态验证码').fill(otp.at(time.time()+offset))
            with monkeypatch.context() as changed:
                changed.setenv('AM114_'+platform.upper()+'_SHA256','0'*64)
                await staff.get_by_text('验证并开通').click()
                await staff.get_by_text(('Mac' if mac_ui else 'Windows')+' 免安装版暂不可用',exact=False).wait_for()
                with store.db() as db:
                    assert not db.execute('SELECT 1 FROM employee_grants').fetchone()
            await staff.get_by_label('谷歌动态验证码').fill(otp.at(time.time()+offset))
            await staff.get_by_text('验证并开通').click()
            await staff.bring_to_front()
            await capture('copy')
            await staff.get_by_text('复制给 AI 的说明',exact=True).click()
            await staff.get_by_text('已复制，请粘贴给本机',exact=False).wait_for()
            note=await staff.evaluate('window.copied')
            path='/am/api/client/'+platform
            assert 'https://172.16.4.114'+path in note and 'X-AM-Install: 1' in note
            assert hashlib.sha256(artifact.read_bytes()).hexdigest() in note
            assert all(word not in note for word in ('am_live_','Bearer',otp.secret,'/am/api/activate','__Host-'))
            assert 'activate --json' in note and 'doctor --json' in note
            assert not downloads and not await staff.get_by_text('下载调用工具').count()
            assert await staff.evaluate("path=>fetch(path,{headers:{'X-AM-Install':'1'}}).then(r=>r.status)",path)==403
            assert await staff.evaluate(status,legacy+'?token=invalid')==400
            with monkeypatch.context() as changed:
                changed.setenv('AM114_'+platform.upper()+'_SHA256','0'*64)
                assert await staff.evaluate(status,legacy)==503
                changed.setenv('AM114_VERIFIED_DEVICE_CERTS','')
                assert await staff.evaluate(status,legacy)==403
            assert await staff.evaluate('path=>fetch(path).then(async r=>[r.status,r.headers.get("Cache-Control"),await r.text()])',legacy)==[200,'no-store',artifact.read_text()]
            if mac_ui:
                # An explicit manual action still supports the legacy signed archive.
                await staff.get_by_text('不用 AI，手动开通').click()
                async with staff.expect_download() as event:
                    await staff.get_by_text('继续开通',exact=True).click()
                downloaded=await event.value
                assert downloaded.suggested_filename=='comfy-am-mac.zip'
                assert (await downloaded.path()).read_bytes()==package.read_bytes()
                await staff.get_by_text('双击打开 Comfy AM',exact=False).wait_for()
            await staff.get_by_text('等待本机工具激活',exact=False).wait_for()
            await staff.get_by_text('2 小时内完成',exact=False).wait_for()
            if mac_ui:
                assert not await staff.get_by_text('下载调用工具').count()
                dialog=staff.locator('dialog[open]').filter(has_text='当前来源 IP')
                refresh=dialog.get_by_role('button',name='刷新',exact=True)
                with monkeypatch.context() as changed:
                    changed.setenv('AM114_VERIFIED_DEVICE_CERTS','')
                    await refresh.click()
                    await dialog.get_by_text('当前设备缺少受管设备证明',exact=False).wait_for()
                    assert not await dialog.get_by_role('button',name='继续开通',exact=True).count()
                    assert await staff.evaluate("fetch('/am/employee/mac').then(r=>r.status)")==403
                await refresh.click()
                await staff.get_by_text('不用 AI，手动开通').click()
                await dialog.get_by_role('button',name='继续开通',exact=True).wait_for()
                async with staff.expect_download() as event:
                    await dialog.get_by_role('button',name='继续开通',exact=True).click()
                assert (await (await event.value).path()).read_bytes()==package.read_bytes()
                with store.db() as db:
                    assert db.execute('SELECT count(*) FROM employee_grants').fetchone()[0]==1
            async with aiohttp.ClientSession() as sdk:
                install_header={'X-AM-Install':'1'}
                for bad in ({},{**install_header,'Origin':origin},{**install_header,'Authorization':'Bearer invalid'}):
                    assert (await sdk.get(origin+path,ssl=client,headers=bad)).status==403
                assert (await sdk.get(origin+path+'?key=invalid',ssl=client,headers=install_header)).status==403
                for _ in range(2):
                    r=await sdk.get(origin+path,ssl=client,headers=install_header)
                    assert r.status==200 and await r.read()==artifact.read_bytes()
                    assert r.headers['Cache-Control']=='no-store'
                with store.db() as db:
                    assert db.execute('SELECT count(*) FROM employee_grants WHERE last IS NULL AND pickup IS NOT NULL').fetchone()[0]==1
                r=await sdk.post(origin+'/am/api/activate',ssl=client,headers={'X-AM-Install':'1'})
                assert r.status==200
                h={'Authorization':'Bearer '+(await r.json())['credential']}
                assert (await sdk.get(origin+'/am/api/me',headers=h,ssl=client)).status==200
                await staff.get_by_text('API 已开通').wait_for()
                await capture('active')
                await staff.reload()
                await staff.get_by_role('button',name='API 访问').click()
                await staff.get_by_text('绑定 IP',exact=False).wait_for()
                await staff.get_by_text('复制给 AI 的说明',exact=True).click()
                active_note=await staff.evaluate('window.copied')
                assert '禁止重新领取' in active_note and 'activate --json' not in active_note
                assert (await sdk.get(origin+path,ssl=client,headers=install_header)).status==200
                if not mac_ui:
                    assert not downloads
                    await staff.evaluate('window.copied=null')
                    await staff.get_by_role('button',name='验证连接',exact=True).click()
                    await staff.get_by_text('请让本机 AI 执行刚复制',exact=False).wait_for()
                    assert await staff.evaluate('window.copied')==active_note
                    await staff.evaluate('()=>{navigator.clipboard.writeText=async()=>{throw Error()}}')
                    await staff.get_by_text('复制给 AI 的说明',exact=True).click()
                    assert await staff.get_by_label('给 AI 的说明',exact=True).input_value()==active_note
                if mac_ui:
                    with store.db(True) as db:
                        admin.write_policy(db,'',dict(programmatic_api_enabled=False))
                    await refresh.click()
                    await dialog.get_by_text('全局程序访问暂时关闭。').wait_for()
                    assert not await dialog.get_by_text('可以直接使用',exact=False).count()
                    assert not await dialog.get_by_text('验证连接').count()
                    await dialog.get_by_text('撤销当前授权').wait_for()
                    with store.db(True) as db:
                        admin.write_policy(db,'',dict(programmatic_api_enabled=True))
                    await refresh.click()
                    await dialog.get_by_text('验证连接').wait_for()
                    await dialog.get_by_text('复制给 AI 的说明').wait_for()
                    # Refresh the policy version after the independent global changes.
                    await panel.reload()
                    await panel.get_by_role('button',name='API 密钥').click()
                    await user.get_by_text('关闭资格').wait_for()
                offset+=30
                await panel.get_by_label('每人 API 在途上限',exact=False).fill('3')
                async with panel.expect_response(lambda r:r.request.method=='POST') as updated:
                    await panel.get_by_text('保存上限').click()
                assert (await updated.value).status==200
                assert (await (await sdk.get(origin+'/am/api/capabilities',headers=h,ssl=client)).json())['inflight']==3
                offset+=30
                await user.get_by_text('暂停提交',exact=True).click()
                await user.get_by_text('恢复提交',exact=True).wait_for()
                assert (await sdk.post(origin+'/am/api/prompt',headers=h,ssl=client,json={})).status==403
                assert not (await (await sdk.get(origin+'/am/api/me',headers=h,ssl=client)).json())['submit']
                if mac_ui:
                    await refresh.click()
                    await dialog.get_by_text('暂停新增提交，仍可查询已有任务。').wait_for()
                    assert not await dialog.get_by_text('可以直接使用',exact=False).count()
                staff.on('dialog',lambda d:d.accept())
                await staff.get_by_text('撤销当前授权').click()
                await staff.locator('dialog[open]').get_by_text('申请 API',exact=True).wait_for()
                assert (await sdk.get(origin+'/am/api/me',headers=h,ssl=client)).status==401
                assert (await sdk.get(origin+path,ssl=client,headers=install_header)).status==403
                assert await staff.evaluate(status,legacy)==403
            await browser.close()
    finally:
        await server.close()
        await admin_server.close()
