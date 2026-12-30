import asyncio
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import importlib.util
from pathlib import Path
import sys
from threading import RLock
from types import SimpleNamespace

import pytest

from deploy import canvas_workspace as workspace


A, B = 'a' * 32, 'b' * 32


@pytest.fixture
def shared(tmp_path, monkeypatch):
    source = Path(__file__).resolve().parents[3] / 'folder_paths.py'
    if source.is_file():
        spec = importlib.util.spec_from_file_location('folder_paths', source)
        folders = importlib.util.module_from_spec(spec)
        args = SimpleNamespace(base_directory=str(tmp_path), models_directory=None)
        monkeypatch.setitem(sys.modules, 'comfy.cli_args', SimpleNamespace(args=args))
        spec.loader.exec_module(folders)
    else:
        folders = SimpleNamespace(get_annotated_filepath=str, get_save_image_path=str)

    class Executor:
        def execute(self, *args):
            return asyncio.run(self.execute_async(*args))

        async def execute_async(self, prompt, prompt_id, extra_data, outputs):
            assert extra_data == {'client_id': prompt_id+'_'+prompt_id, 'sensitive': 1}
            await asyncio.sleep(0)
            assert workspace.current() == prompt_id
            path = Path(folders.get_output_directory()) / 'same.mp4'
            path.write_text(prompt_id)
            await asyncio.sleep(0)
            assert path.read_text() == prompt_id
            return path

    queued = []
    records = {}
    def history(prompt_id=None, max_items=None, offset=-1, map_function=None):
        return {key: map_function(value) if map_function else value for key, value in records.items()
                if prompt_id is None or prompt_id == key}

    server = SimpleNamespace(prompt_queue=SimpleNamespace(
        put=queued.append, history=records, mutex=RLock(), get_history=history,
        get_current_queue_volatile=lambda: ([], queued.copy()),
        get_current_queue=lambda: ([], deepcopy(queued)), get_tasks_remaining=lambda: len(queued)))
    monkeypatch.setitem(sys.modules, 'execution', SimpleNamespace(PromptExecutor=Executor, MAXIMUM_HISTORY_SIZE=5))
    monkeypatch.setitem(sys.modules, 'folder_paths', folders)
    workspace.install(server, tmp_path)
    return folders, server.prompt_queue, queued, Executor()


@pytest.mark.parametrize('invalid', [None, '', 'A'*32, 'a'*31, 'a'*33, '../'+A, A+'\n'])
def test_bad_token(invalid):
    with pytest.raises(ValueError), workspace.context(invalid):
        pytest.fail('accepted invalid token')


def test_context(shared, tmp_path):
    folders, queue, _, executor = shared
    with pytest.raises(PermissionError):
        folders.get_input_directory()
    with pytest.raises(PermissionError):
        queue.put((0, 'id', {}, {}, [], {}))
    with pytest.raises(PermissionError):
        executor.execute({}, A, {'_am_workspace': A})
    with workspace.context(A):
        with pytest.raises(RuntimeError), workspace.context(B):
            raise RuntimeError
        for kind in ('input', 'output', 'temp'):
            directory = Path(getattr(folders, f'get_{kind}_directory')())
            assert directory == tmp_path.resolve() / 'workspaces' / A / kind
            assert directory.is_dir()
    with pytest.raises(PermissionError):
        workspace.current()


def test_real_comfy_helpers(shared):
    folders = shared[0]
    if not hasattr(folders, 'annotated_filepath'):
        pytest.skip('requires checkout inside ComfyUI')
    with workspace.context(A):
        image = Path(folders.get_annotated_filepath('same.png'))
        image.write_bytes(b'A')
        (image.parent / 'only-a').mkdir()
        preview = Path(folders.get_directory_by_type('temp'))
        assert preview / 'same.png' == Path(folders.get_annotated_filepath('same.png [temp]'))
        assert Path(folders.get_save_image_path('test', str(preview))[0]) == preview
        assert folders.get_input_subfolders() == ['only-a']
    with workspace.context(B):
        assert not folders.exists_annotated_filepath('same.png')
        assert not folders.exists_annotated_filepath(str(image))
        assert not folders.get_input_subfolders()
        with pytest.raises(PermissionError):
            folders.get_annotated_filepath('same.png', str(image.parent))
        with pytest.raises(PermissionError):
            folders.get_save_image_path('test', str(preview))
        with pytest.raises(ValueError):
            folders.get_annotated_filepath('../../'+A+'/input/same.png')


def test_worker_threads_and_interleaved_prompts(shared, tmp_path):
    folders, queue, queued, executor = shared
    for user in (A, B):
        with workspace.context(user):
            queue.put((1, user, {}, {'_am_workspace': B, 'client_id': user+'_'+user}, [], {'sensitive': 1}))

    def arguments(item):
        assert '_am_workspace' not in item[3]
        return item[2], item[1], {**item[3], **item[5]}, item[4]

    args = list(map(arguments, deepcopy(queued)))
    expected = [tmp_path.resolve() / 'workspaces' / user / 'output' / 'same.mp4' for user in (A, B)]
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(lambda a: executor.execute(*a), args)) == expected
        with pytest.raises(PermissionError):
            pool.submit(folders.get_output_directory).result()

    async def interleave():
        return await asyncio.gather(*(executor.execute_async(*a) for a in args))

    assert asyncio.run(interleave()) == expected


def test_workspace_link(shared, tmp_path):
    folders = shared[0]
    with workspace.context(A):
        target = Path(folders.get_input_directory()).parent
    try:
        (target.parent / B).symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip('symlink privilege unavailable')
    with workspace.context(B), pytest.raises(PermissionError):
        folders.get_input_directory()


def test_queue_scope_history_pagination_and_retention(shared):
    _, queue, queued, _ = shared
    for token, key in ((A, 'one'), (B, 'two'), (A, 'three'), (B, 'four')):
        with workspace.context(token):
            queue.put((1, key, {}, {'client_id': token+'_tab'}, [], {}))
    assert queue.get_tasks_remaining() == 4
    with workspace.context(A):
        assert queue.global_tasks_remaining() == 4
        assert queue.get_tasks_remaining() == 2
        assert [i[1] for i in queue.get_current_queue_volatile()[1]] == ['one', 'three']
        assert queue.get_current_queue()[1][0][3] == {'client_id': 'tab'}
        with pytest.raises(ValueError):
            queue.put((1, 'two', {}, {}, [], {}))
        with pytest.raises(PermissionError):
            queue.put((1, 'five', {}, {'client_id': B+'_tab'}, [], {}))
    queue.history.update({item[1]: item[:5] for item in queued})
    queued.clear()
    assert len(queue.get_history()) == 4
    with workspace.context(A):
        assert queue.get_history('two', map_function=lambda _: pytest.fail('wrong owner')) == {}
        assert list(queue.get_history(max_items=1)) == ['three']
        assert list(queue.get_history(max_items=1, offset=0)) == ['one']
        assert queue.get_history(map_function=lambda item: item[1]) == {'one': 'one', 'three': 'three'}
        for i in range(150):
            queue.put((1, str(i), {}, {}, [], {}))
            queued.clear()
        assert workspace.owner('one') == A
        assert workspace.owner('0') is None


def test_real_websocket_routing_and_reconnect(shared, monkeypatch):
    from aiohttp import web, WSServerHandshakeError
    from aiohttp.test_utils import TestClient, TestServer
    from deploy import canvas_events
    flags = SimpleNamespace(get_server_features=lambda: {'ok': True})
    monkeypatch.setitem(sys.modules, 'comfy_api', SimpleNamespace(feature_flags=flags))
    _, queue, _, _ = shared
    for user, prompt_id in ((A, 'one'), (B, 'two'), (A, 'three')):
        with workspace.context(user):
            queue.put((1, prompt_id, {}, {}, [], {}))

    class Server:
        app = web.Application()
        sockets = {}
        sockets_metadata = {}
        client_id = last_node_id = last_prompt_id = None
        pending = []

        def get_queue_info(self):
            return {'exec_info': {'queue_remaining': queue.get_tasks_remaining()}}

        def send_sync(self, *args):
            self.pending.append(args)

        async def send(self, event, data, sid=None):
            if isinstance(event, int):
                await self.send_bytes(event, b'preview', sid)
            else:
                await self.send_json(event, data, sid)

        async def send_bytes(self, event, data, sid=None):
            await self.sockets[sid].send_bytes(data)

        async def send_json(self, event, data, sid=None):
            await self.sockets[sid].send_json({'type': event, 'data': data})

    @web.middleware
    async def guard(request, handler):
        with workspace.context(request.headers['X-AM-Workspace']):
            return await handler(request)

    async def run():
        server = Server()
        canvas_events.install(server)
        server.app.middlewares.insert(0, guard)
        async with TestClient(TestServer(server.app)) as client:
            def connect(user, sid):
                return client.ws_connect('/ws?clientId='+sid, headers={'X-AM-Workspace': user})

            a, b = A+'_tab', B+'_tab'
            with pytest.raises(WSServerHandshakeError):
                await connect(A, b)
            first, other = await connect(A, a), await connect(B, b)
            for ws, count in ((first, 2), (other, 1)):
                assert (await ws.receive_json())['data'] == {
                    'sid': 'tab', 'status': {'exec_info': {'queue_remaining': count}}}
            replacement = await connect(A, a)
            assert (await replacement.receive_json())['data']['sid'] == 'tab'
            await first.close()
            await replacement.send_json({'type': 'feature_flags', 'data': {}})
            assert (await replacement.receive_json())['type'] == 'feature_flags'
            with workspace.context(A):
                server.send_sync('progress', {'prompt_id': 'one'}, b)
                server.send_sync('progress', {'prompt_id': 'two'}, a)
                server.send_sync('progress', {'prompt_id': 'one'})
                server.send_sync(2, b'secret', b)
                server.send_sync(4, (b'image', {'prompt_id': 'two'}), a)
                server.send_sync('progress', {'prompt_id': 'one'}, a)
                server.send_sync(2, b'own', a)
            server.send_sync(2, b'unbound', b)
            await server.send_bytes(2, b'forbidden', b)
            server.send_sync('status', {'queue_remaining': 99})
            for args in server.pending:
                await server.send(*args)
            assert (await replacement.receive_json())['data']['prompt_id'] == 'one'
            assert await replacement.receive_bytes() == b'preview'
            for ws, count in ((replacement, 2), (other, 1)):
                assert (await ws.receive_json())['data'] == {'status': {'exec_info': {'queue_remaining': count}}}
                await ws.close()

    asyncio.run(asyncio.wait_for(run(), 8))


def test_pool_execution_never_uses_an_account_directory(shared, tmp_path):
    _, _, _, executor = shared
    binding = workspace.run_binding(A)
    extra = dict(client_id=A+'_'+A, sensitive=1, **binding)
    result = executor.execute({}, A, deepcopy(extra))
    assert result == tmp_path.resolve()/'executions'/A/'output'/'same.mp4'
    assert not (tmp_path/'workspaces'/A).exists()
    with pytest.raises(PermissionError):
        executor.execute({}, A, {'_am_workspace': str(binding['_am_workspace'])})
    with pytest.raises(ValueError):
        workspace.run_binding('../'+A)


def test_direct_file_access_is_scoped(tmp_path):
    workspace.check_run_path(tmp_path, A, tmp_path/'executions'/A/'input'/'ok.png')
    for name in [tmp_path/'pending.sqlite3',tmp_path/'executions'/B/'input'/'other.png',
                 '/etc/am114-native/1/accounts.json','/home/ubuntu/work/ComfyUI/input/other']:
        with pytest.raises(PermissionError):
            workspace.check_run_path(tmp_path, A, name)
