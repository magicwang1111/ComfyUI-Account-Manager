"""Synthetic historical records only. Never reads the real account registry."""
import json
import os
from pathlib import Path
from types import SimpleNamespace

from test_provider_worker import GEN, SHOW, setup
from urllib.parse import parse_qsl, urlsplit, urlencode
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from deploy import canvas_media, canvas_workspace


@pytest.mark.asyncio
async def test_legacy_video_binding(tmp_path, monkeypatch):
    token = 'a'*32
    accounts = tmp_path/'accounts.json'
    accounts.write_text(json.dumps({token:'alice', 'b'*32:'bob'}))
    monkeypatch.setenv('AM114_NATIVE_ACCOUNTS', str(accounts))
    monkeypatch.setenv('AM114_NATIVE_PORT', '8180')
    task = '2026-12-30/alice/'+'1'*32
    old = task+'/video_1/tmp12345678.mp4'
    new = task+'/video/Wan3_20261230_112030_00001_.mp4'
    aliases = tmp_path/'video_aliases.json'
    aliases.write_text(json.dumps({old:new}))
    (tmp_path/new).parent.mkdir(parents=True)
    (tmp_path/new).write_bytes(b'0123456789')
    query = dict(type='output', filename='tmp12345678.mp4', subfolder=task+'/video_1')

    async def handle(request):
        with canvas_workspace.context(request.headers['X-Test-Owner']):
            return await canvas_media.view(request, {'output':tmp_path})

    app = web.Application()
    app.router.add_get('/api/view', handle)
    async with TestClient(TestServer(app)) as client:
        async def fetch(owner=token, **headers):
            return await client.get('/api/view', params=query, headers={'X-Test-Owner':owner, **headers})
        if os.name == 'posix':
            aliases.write_text(json.dumps({old:new}))
            response = await fetch(Range='bytes=2-5')
            assert response.status == 206 and response.headers['Content-Range'] == 'bytes 2-5/10'
            assert await response.read() == b'2345'
            response = await fetch()
            assert response.status == 200 and await response.read() == b'0123456789'
            assert (await fetch(Range='bytes=99-')).status == 416
        assert (await fetch('b'*32)).status == 403
        aliases.write_text(json.dumps({old:new.replace('/alice/', '/bob/')}))
        assert (await fetch()).status == 403


@pytest.mark.skipif(os.name != 'posix', reason='Linux ACL plan')
def test_read_only_acl_plan(tmp_path, monkeypatch):
    from deploy import restore_114_media as migration
    monkeypatch.setattr(migration, 'BASE', tmp_path)
    monkeypatch.setattr(migration.pwd, 'getpwnam', lambda user: SimpleNamespace(pw_uid=os.getuid()))
    commands = {}

    def record(cmd, pass_fds, check):
        assert check is True
        assert cmd[:2] == ['setfacl','-m'] and cmd[3] == f'/proc/self/fd/{pass_fds[0]}'
        commands[Path(cmd[3]).resolve()] = cmd[2]

    monkeypatch.setattr(migration.sp, 'run', record)
    expected = {}
    for root in ['input','output',*(f'temp/{p}/temp' for p in range(8180,8188))]:
        folder = tmp_path/root/'alice'
        folder.mkdir(parents=True)
        folder.parent.chmod(0o750)
        folder.chmod(0o700)
        (folder/'file').touch(mode=0o600)
        (folder/'.private').touch(mode=0o600)
        (folder/'link').symlink_to(folder/'file')
        expected[folder] = 'u:ubuntu:rx'
        expected[folder/'file'] = 'u:ubuntu:r'
    migration.repair_read_access()
    assert commands == expected


def test_native_video_and_widget(setup, tmp_path):
    registry, context, calls = setup
    ref = registry[GEN]().call_provider(prompt='synthetic')[0]
    context.node_id = '2'
    preview = registry[SHOW]().call_provider(video_url=ref)
    assert len(calls) == 1 and preview['result'] == (ref,)
    link = urlsplit(preview['ui']['video_url'][0])
    assert link.path == '/api/view' and not link.netloc
    descriptor = dict(parse_qsl(link.query))
    assert preview['ui']['video'] == [descriptor]
    assert (tmp_path/descriptor['subfolder']/descriptor['filename']).is_file()


def test_public_video_name(setup):
    import re
    registry, context, _ = setup
    ref = registry[GEN]().call_provider(prompt='synthetic')[0]
    context.node_id = '2'
    ui = registry[SHOW]().call_provider(video_url=ref)['ui']
    file = ui['video'][0]
    assert file['subfolder'] == 'video'
    assert re.fullmatch(r'Wan3_\d{8}_\d{6}_00001_\.mp4', file['filename'])


@pytest.mark.skipif(os.name != 'posix', reason='Linux migration')
def test_history_reindex():
    from deploy.restore_114_media import history
    from uuid import UUID
    job = str(UUID(int=1))
    folder = '2026-12-30/alice/'+UUID(job).hex
    old = dict(type='output', filename='unchanged.mp4', subfolder=UUID(job).hex+'/video_1')
    url = '/api/view?'+urlencode(old)
    data = dict(prompt=[0,job,{}, {}, []], outputs={'2':dict(video_url=[url])})
    files = ['video_1/unchanged.mp4']
    ui = history(job,1,2,folder,files,data)['outputs']['2']
    expected = dict(old,subfolder=folder+'/video_1')
    assert ui['video'] == [expected] and ui['video_url'] == ['/api/view?'+urlencode(expected)]
    recovered = history(job,1,2,folder,files,None)
    assert recovered['outputs']['recovered']['video'] == [expected]
    assert recovered['prompt'][2] == {}
