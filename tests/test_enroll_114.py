import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from monitor.device_issuer import application
from monitor.enroll_114 import SOURCES, edge, peer
from monitor.security.source import matches
from monitor.security import enrollment
from test_api_keys import tls_pair
from test_device_registration import device, issuer
from test_passkey import lab


def test_employee_deployments():
    deploy = Path(__file__).resolve().parents[1] / 'deploy'
    for name in ('enrollment', 'staff', 'crl'):
        script = (deploy / f'install_114_{name}.sh').read_text(encoding='utf-8')
        assert 'IPAddressAllow=' + ' '.join(SOURCES) + '\n' in script
        assert ' in ' + ' '.join(SOURCES) + '; do' in script
    assert 'IPAddressAllow=0.0.0.0/0' not in (deploy/'install_114_monitor.sh').read_text(encoding='utf-8')


def test_employee_sources_are_not_limited_to_known_subnets():
    assert SOURCES == ('0.0.0.0/0',)
    for ip in ('172.100.19.36', '172.100.61.252', '10.81.7.1', '192.168.55.2', '192.0.2.1'):
        assert matches(ip, SOURCES)
    assert not matches('::1', SOURCES)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != 'linux', reason='SO_PEERCRED requires Linux')
async def test_split_issuer(tmp_path):
    store, users, ctx = lab(tmp_path)
    networks = ('127.0.0.1/32',)
    cfg = SimpleNamespace(device_registration=True, networks={'staff':networks})
    allowed_uid = os.getuid()
    backend = application(cfg, users.database, *issuer(), local_peer=lambda req: peer(req, allowed_uid))
    runner = web.AppRunner(backend)
    await runner.setup()
    path = str(tmp_path/'issuer.sock')
    await web.UnixSite(runner, path).start()
    server, client, _, _ = tls_pair(tmp_path)
    service = TestServer(edge(path, networks))
    await service.start_server(ssl=server)
    try:
        async with ClientSession() as session:
            data = device()[1]
            async def post(route, **headers):
                return await session.post(service.make_url(route), json=data, ssl=client, headers=headers)
            assert (await post('/request', Origin='null')).status == 403
            assert (await post('/request', **{'X-Device-Source':'192.0.2.1'})).status == 200
            row = enrollment.listing(store)[0]
            assert row['ip'] == '127.0.0.1'
            assert await (await post('/poll')).json() == {'state':'pending'}
            with store.db(True) as db:
                enrollment.decide(store, db, dict(ctx,device_registration=True), 'admin', row['id'], 'passkey_approve')
            assert (await (await post('/poll')).json())['state'] == 'approved'
            allowed_uid += 1
            assert (await post('/poll')).status == 502
    finally:
        await service.close()
        await runner.cleanup()
