"""Run with pytest under isolated Linux. Real curl + local mTLS gateway, simulated Keychain only."""
import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestServer, unused_port

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT/'tests'),str(ROOT/'client')]
from test_employee_api import staff
from test_api_keys import tls_pair
from comfy_am import mac_keychain as mac, APIError
from monitor.security import employee
from monitor.canvas_tracking import install
from monitor.pool_gateway import PoolTracker
from monitor.staff_114 import Staff, application
from monitor.store import Store


@pytest.mark.asyncio
async def test_python_edition_mtls(staff, tmp_path, monkeypatch):
    auth,ctx,otp = staff
    tls,_,pem,fp = tls_pair(tmp_path)
    ca = tmp_path/'trust.pem'
    ca.write_bytes(pem)
    with auth.store.db(True) as db:
        db.execute("UPDATE enrollments SET cert=? WHERE id='a'",(fp,))
    monkeypatch.setenv('AM114_VERIFIED_DEVICE_CERTS',fp)
    ctx['certificate']=fp
    auth.context=lambda *args:Staff.context(auth,*args)
    path=Store(tmp_path/'monitor.sqlite3').path
    install(path)
    port=unused_port()
    host=f'127.0.0.1:{port}'
    site=TestServer(application(auth,host,['127.0.0.0/8'],'shared',tracking=PoolTracker(path,auth)),port=port)
    await site.start_server(ssl=tls)
    saved={}
    def keychain(account, value=None):
        if value:
            saved[account]=value
        return saved[account]
    address='127.0.0.1'
    run=mac._run
    def curl(args, headers):
        assert args[-1].startswith('https://'+host+'/') and 'am_live_' not in str(args)
        return run([*args,'--cacert',str(ca),'--interface',address],headers)
    monkeypatch.setattr(mac,'sys',SimpleNamespace(platform='darwin'))
    monkeypatch.setattr(mac,'_identity',lambda: (fp,str(tmp_path/'pair.pem')))
    monkeypatch.setattr(mac,'_keychain',keychain)
    monkeypatch.setattr(mac,'_run',curl)
    monkeypatch.setattr(mac,'BASE','https://'+host)
    try:
        check = lambda: mac._http(str(tmp_path/'pair.pem'),'GET','/am/api/device-check')
        assert (await asyncio.to_thread(check))['certificate']==fp
        with auth.store.db() as db:
            assert not db.execute('SELECT 1 FROM employee_grants').fetchone()
        employee.portal(auth,ctx,'s','u','apply',otp.now())
        first=await asyncio.to_thread(mac.transport,'ACTIVATE','/am/api/me')
        assert first['device_valid'] and first['ip_match'] and saved[fp] not in str(first)
        assert (await asyncio.to_thread(mac.transport,'GET','/am/api/me'))['eligible']
        address='127.0.0.2'
        with pytest.raises(APIError) as mismatch:
            await asyncio.to_thread(check)
        assert mismatch.value.data['error']=='api_ip_denied'
        with pytest.raises(APIError) as err:
            await asyncio.to_thread(mac.transport,'GET','/am/api/me')
        assert err.value.data['error']=='api_ip_denied'
        address='127.0.0.1'
        assert (await asyncio.to_thread(mac.transport,'GET','/am/api/me'))['ip_match']
        employee.portal(auth,ctx,'s','u','revoke')
        with pytest.raises(APIError) as err:
            await asyncio.to_thread(mac.transport,'GET','/am/api/me')
        assert err.value.data['error']=='api_key_revoked'
    finally:
        await site.close()
