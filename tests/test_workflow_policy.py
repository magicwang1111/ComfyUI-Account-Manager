import asyncio
import importlib
import json
import sys
import threading
from types import ModuleType, SimpleNamespace
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from monitor.security import Store


pkg = ModuleType('isolated_worker_tests')
pkg.__path__ = [str(Path(__file__).parents[1] / 'utils')]
sys.modules[pkg.__name__] = pkg
policy = importlib.import_module(pkg.__name__ + '.workflow_policy')


def graph(kind='EmptyImage', **fields):
    return {'1': {'class_type': kind, 'inputs': fields}}


def item(name, prompt):
    return (1, name, prompt, {}, ['1'], {})


@pytest.fixture
def worker(tmp_path, monkeypatch):
    env = SimpleNamespace(get_input_directory=lambda: tmp_path / 'input',
                          get_temp_directory=lambda: tmp_path / 'temp',
                          get_output_directory=lambda: tmp_path / 'output', get_save_image_path=Mock())
    core = {name: type(name, (), {}) for name in policy.CORE}
    monkeypatch.setitem(sys.modules, 'nodes', SimpleNamespace(**core, NODE_CLASS_MAPPINGS=core))
    with patch.dict(sys.modules, {'folder_paths': env, 'server': SimpleNamespace(PromptServer=object),
            'execution': SimpleNamespace(PromptQueue=object, MAXIMUM_HISTORY_SIZE=1000),
            pkg.__name__ + '.config': SimpleNamespace(INSTANCE_LOG_FILE='')}):
        access = importlib.import_module(pkg.__name__ + '.access_control')
    lock = threading.RLock()
    queue = SimpleNamespace(put=Mock(), get_flags=Mock(), queue=[], mutex=lock,
                            not_empty=threading.Condition(lock), task_counter=0, currently_running={})
    server = SimpleNamespace(prompt_queue=queue, user_manager=None, queue_updated=Mock())
    users = access.UsersDB(tmp_path / 'users.json')
    users.save_users({'u': {'username': 'alice'}, 'a': {'username': 'boss', 'admin': True}})
    store = Store(users.database)
    store.initialize()
    ac = access.AccessControl(users, server, security_store=store)
    ac.set_current_user_id('u')
    ac.instance_port = 8180
    ac.scheduler = access.SchedulerStore(str(tmp_path / 'queue.sqlite3'))
    return ac


@pytest.mark.parametrize('kind,fields', [
    ('Load Text File', {}), ('Save Text File', {}), ('Unreviewed', {}),
    ('LoadImage', {'image': '/outside.png'}), ('LoadImageMask', {'image': 'another [output]'}),
    ('LoadImage', {'image': ['2', 0]}), ('SaveImage', {'filename_prefix': '../outside'}),
    ('SaveImage', {'filename_prefix': 'C:\\other'}), ('SaveImage', {'filename_prefix': ['2', 0]}),
    ('CheckpointLoaderSimple', {'ckpt_name': 'sample.bin'}), ('CLIPLoader', {'clip_name': None}),
])
def test_reject_before_enqueue(worker, kind, fields):
    with pytest.raises(policy.Denied):
        worker.user_queue_put(item('blocked', graph(kind, **fields)))
    assert worker.scheduler.get_job('blocked') is None


def test_basic_image_profile(worker):
    for kind, params in [('LoadImage', {'image': 'photos/pic.png [input]'}),
                         ('SaveImage', {'filename_prefix': 'results/photo'}),
                         ('CheckpointLoaderSimple', {'ckpt_name': 'demo/base.safetensors'})]:
        worker.check_workflow(graph(kind, **params), 'u')
    worker.user_queue_put(item('ok', graph()))
    entry, _ = worker.user_queue_get(timeout=0)
    assert entry[1] == 'ok'


def test_changed_mapping_rejected(worker):
    sys.modules['nodes'].NODE_CLASS_MAPPINGS['EmptyImage'] = object
    with pytest.raises(policy.Denied, match='implementation'):
        worker.check_workflow(graph(), 'a')


def test_owner_must_be_current_context(worker):
    worker.set_current_user_id('a', True)
    worker.set_current_user_id(None)
    with pytest.raises(policy.Denied, match='missing_owner'):
        worker.user_queue_put(item('stale', graph()))
    worker.set_current_user_id('u')
    with pytest.raises(policy.Denied, match='invalid_owner'):
        worker.user_queue_put(item('wrong', graph()) + ('a',))


def test_redirected_directory(worker):
    with patch.object(Path, 'is_symlink', return_value=True), pytest.raises(policy.Denied, match='redirected'):
        worker.check_workflow(graph('LoadImage', image='local.png'), 'u')


@pytest.mark.parametrize('uid,change', [('u', {'disabled': True}), ('', {'mode': 'emergency'})])
def test_revocation_after_enqueue(worker, uid, change):
    worker.user_queue_put(item('before', graph()))
    with worker.security_store.db(True) as db:
        db.execute('INSERT INTO policy VALUES (?,?,1)', (uid, json.dumps(change)))
    assert worker.user_queue_get(timeout=0) is None
    job = worker.scheduler.get_job('before')
    assert job['status'] == 'failed'
    assert not worker.server.prompt_queue.currently_running
    assert not worker._claim_blocked


def test_local_queue_rechecks(worker):
    worker.scheduler = None
    worker.user_queue_put(item('local', graph()))
    with worker.security_store.db(True) as db:
        db.execute('INSERT INTO policy VALUES (?,?,1)', ('u', '{"disabled":true}'))
    assert worker.user_queue_get(timeout=0) is None
    assert not worker.server.prompt_queue.currently_running


def test_policy_offline(worker):
    worker.security_store.file.rename(worker.security_store.root / 'offline')
    with pytest.raises(policy.Denied, match='policy_unavailable'):
        worker.check_workflow(graph(), 'a')


def test_http(worker, caplog):
    async def run():
        @web.middleware
        async def identity(request, handler):
            request['user_id'] = 'a'
            return await handler(request)

        async def native(request):
            body = await request.json()
            if body.get('prompt') == graph(color=42):
                worker.user_queue_put(item('changed', graph('Unreviewed')))
            return web.json_response({'accepted': True})

        app = web.Application(middlewares=[identity, policy.admission(worker.check_workflow, True)])
        app.router.add_post('/{route:.*}', native)
        async with TestClient(TestServer(app)) as client:
            for path in policy.ROUTES:
                r = await client.post(path, json={'prompt': graph('Unreviewed', text='private-demo')})
                assert r.status == 403 and 'private-demo' not in await r.text()
                assert (await client.post(path, json={'prompt': graph()})).status == 200
                assert (await client.post(path, json={'prompt': graph(color=42)})).status == 403
                assert (await client.post(path, json={'prompt': graph(), 'changed': True})).status == 400
                assert (await client.post(path, data='{')).status == 400
            assert (await client.post('/other', json={})).status == 200
    asyncio.run(run())
    assert 'private-demo' not in caplog.text


def test_http_audit_never_stores_payload(worker):
    from monitor.security.http import ingress

    async def run():
        @web.middleware
        async def identity(request, handler):
            request['user_id'] = 'u'
            request['user'] = 'alice'
            return await handler(request)

        async def native(request):
            pytest.fail('Unexpected dispatch')

        app = web.Application(middlewares=[ingress(worker.security_store), identity,
                                          policy.admission(worker.check_workflow, True)])
        app.router.add_post('/prompt', native)
        async with TestClient(TestServer(app)) as client:
            payload = {'prompt': graph('PrivateDemoNode', text='PrivateDemoText')}
            assert (await client.post('/prompt', json=payload)).status == 403
            assert (await client.post('/prompt', data='{')).status == 400
    asyncio.run(run())
    with worker.security_store.db() as db:
        events = db.execute("SELECT name,detail FROM events WHERE kind='workflow_denied' ORDER BY id").fetchall()
    assert [tuple(e) for e in events] == [('alice', '/prompt unapproved_node'), ('alice', '/prompt invalid_graph')]


@pytest.mark.parametrize('body,reason', [
    ('{"a":1,"a":2}', 'ambiguous_json'),
    ('{"a":{"color":1,"color":2}}', 'ambiguous_json'),
    ('{"number":NaN}', 'invalid_number'),
    ('{"number":1e999}', 'invalid_number'),
    ('{"number":-Infinity}', 'invalid_number'),
])
def test_unambiguous_json(body, reason):
    with pytest.raises(policy.Denied, match=reason):
        policy.parse_submission(body)


def test_prompt_text_kept_verbatim():
    data = {'prompt': graph('CLIPTextEncode', text='"studio"\n{scene} % 100 & <light> \u4e2d\u6587'), 'number': 0.01}
    assert policy.parse_submission(json.dumps(data)) == data

@pytest.mark.parametrize('extra', [
    {'extra_data': {'provider': 'demo'}}, {'extra_data': {'extra_pnginfo': []}},
    {'partial_execution_targets': ['2']}, {'number': True}, {'front': 'false'},
    {'client_id': {}}, {'workflow_metadata': []}, {'prompt_id': 42},
])
def test_submission_fields(extra):
    with pytest.raises(policy.Denied, match='invalid_envelope'):
        policy.submission_graph({'prompt': graph(), **extra}, '/api/prompt')


def test_editor_metadata_only_on_native_routes():
    payload = {'prompt': graph(), 'client_id': 'editor', 'partial_execution_targets': ['1'],
               'extra_data': {'extra_pnginfo': {'workflow': {'nodes': []}}}}
    assert policy.submission_graph(payload, '/prompt') == graph()
    with pytest.raises(policy.Denied, match='invalid_envelope'):
        policy.submission_graph(payload, '/am/api/prompt')

@pytest.mark.parametrize('value', [['1', True], ['1', -1], ['1', 1], ['missing', 0],
                                   ['1', 0, 0], {'id': '1'}, 'local.png'])
def test_image_connection(worker, value):
    data = graph()
    data['2'] = graph('PreviewImage', images=value)['1']
    with pytest.raises(policy.Denied):
        worker.check_workflow(data, 'u')


def test_typed_graph(worker):
    data = graph('PreviewImage', images=['2', 0])
    data['2'] = graph('LoadImage', image='photo.png')['1']
    worker.check_workflow(data, 'u')
    data['1']['inputs']['images'][1] = 1
    with pytest.raises(policy.Denied, match='invalid_link'):
        worker.check_workflow(data, 'u')


@pytest.mark.parametrize('update', [{'inputs': {'color': False}}, {'inputs': {'other': 'x'}},
                                    {'_meta': {'title': []}}, {'custom': {}}])
def test_node_shape(worker, update):
    data = graph()
    data['1'].update(update)
    with pytest.raises(policy.Denied):
        worker.check_workflow(data, 'u')
