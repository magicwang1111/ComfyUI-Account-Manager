"""Exercise the real administrator routes against synthetic workspaces in a loopback server."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import tempfile
import time
from unittest.mock import patch
from playwright.async_api import async_playwright, expect

from monitor import local_policy, canvas_accounts
from monitor.connection_storage import atomic_json
from monitor.upload_metrics import UploadStore
from test_monitor_http import client_for, signin


async def exercise(root, out):
    async def call(path, kind, payload):
        if kind == 'uploads': return [],False
        assert kind == 'policy'
        return dict(config=dict(upload_monitor_enabled=True),users=[],leases=[],quotas={},events=[])
    slots=root/'slots.db'
    with patch.object(local_policy,'call',call), patch.object(canvas_accounts,'SLOTS',slots), patch.dict(
            os.environ, AM114_POOL='1', AM_POLICY_SOCKET='fixture'):
        client,state,records,password=await client_for(root)
        try:
            now=time.time()
            with state.security.db(True) as db:
                for i,name in enumerate(('Ming','Lin','June','Hao','Ning','Wen','Jane','Yu','Rui','Lu')):
                    uid='staff'+str(i)
                    records[uid]=dict(username=name,passkey_only=True)
                    canvas_accounts.account(uid,slots)
                    if i%3!=2:
                        db.execute('INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?,?,?,0)',
                                   (uid,uid,name,0,'dev','ip','443',now-800,now-40-i%3*480,now+600))
            state.config.users.write_text(json.dumps(records),encoding='utf8')
            assert (await signin(client,state,password)).status==200
            upload=UploadStore(state.gateway,8180)
            row=dict(upload_id='synthetic',started_at=now-6,authenticated_user_id='staff0',authenticated_username='Ming',
                     instance_port=8180,stage='completed',success=True,slow=False,file_count=1,file_bytes=2500000,
                     file_average_bps=1250000,file_receive_seconds=2,receive_seconds=2,post_receive_seconds=1,
                     duration_seconds=3,handler_completed_at=now-3,files=[dict(extension='.png')],diagnostics=[],
                     request_source='web',curve=[[2,2500098,2500000,1250049]])
            upload.persist([], [row], {'upload_retention_days':7})
            upload.close()
            atomic_json(state.gateway/'health.json',dict(at=time.time(),enabled=True,failures=0,dropped=0))
            async with async_playwright() as playwright:
                browser=await playwright.chromium.launch(headless=True,channel='msedge')
                page=await browser.new_page(viewport={'width':1490,'height':1050})
                errors=[]
                page.on('pageerror',lambda e:errors.append(str(e)))
                page.set_default_timeout(6500)
                origin=state.config.origin
                await page.context.add_cookies([dict(name=c.key,value=c.value,url=origin) for c in client.session.cookie_jar])
                await page.goto(origin+'/#administration')
                frame=page.frame_locator('.workbench-frame')
                await expect(frame.locator('#pool-access')).to_be_visible()
                await expect(frame.locator('#port-config')).to_be_hidden()
                await page.screenshot(path=out/'ports.png')
                await frame.locator('#pool-ports button').nth(1).click()
                await expect(frame.locator('#accounts tr')).to_have_count(3)
                await frame.locator('#pool-search').fill('Ming')
                await expect(frame.locator('#accounts tr')).to_have_count(2)
                page.once('dialog',lambda d:d.accept())
                await frame.locator('#accounts button').click()
                await expect(frame.locator('#accounts .presence')).to_have_text('离线')
                await page.locator('nav [data-view="uploads"]').click()
                await frame.locator('#history button').first.wait_for()
                await expect(frame.locator('#gateway-state')).to_contain_text('网关采集正常')
                await page.screenshot(path=out/'uploads.png')
                await frame.locator('#history button').first.click()
                await expect(frame.locator('#detail')).to_be_visible()
                await frame.locator('#close-detail').click()
                await frame.locator('#user').select_option('staff1')
                await expect(frame.locator('#history')).to_contain_text('暂无')
                await browser.close()
                assert not errors,errors
                print('OK: workspaces, port filter, search, disconnect, history, upload details, account filter')
        finally:
            await client.close()


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--out',type=Path,required=True)
    args=parser.parse_args()
    args.out.mkdir(exist_ok=True,parents=True)
    with tempfile.TemporaryDirectory() as folder:
        asyncio.run(exercise(Path(folder),args.out))
