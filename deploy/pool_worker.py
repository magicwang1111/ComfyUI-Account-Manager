"""Attach the private 114 intake and dispatcher to a real ComfyUI main.py process."""
import asyncio
import base64
from collections import deque
import json
import os
from pathlib import Path
import re
import shutil
import socket
import struct
import subprocess
import threading
import time
import uuid

from aiohttp import web
from PIL import Image

if __package__:
    from . import business_nodes, canvas_114, canvas_events, canvas_media, canvas_workspace as workspace
    from . import pool_calls, pool_checkpoint, pool_home, pool_media as media, provider_client, provider_worker
    from .pool_home import require, check_id
else:
    import business_nodes, canvas_114, canvas_events, canvas_media, canvas_workspace as workspace
    import pool_calls, pool_checkpoint, pool_home, pool_media as media, provider_client, provider_worker
    from pool_home import require, check_id


persist = pool_calls.persist


def history_adapter(original, worker):
    class History:
        FUNCTION = 'list_tasks'
        OUTPUT_NODE = True
        RETURN_TYPES = original.RETURN_TYPES
        RETURN_NAMES = original.RETURN_NAMES
        CATEGORY = original.CATEGORY

        @classmethod
        def INPUT_TYPES(cls):
            fields = dict(original.INPUT_TYPES()['required'])
            fields['task_ids'] = ('STRING', {'default': '', 'tooltip': '114 本人交付记录，填平台任务编号或留空'})
            return {'required': fields}

        @classmethod
        def IS_CHANGED(cls, **kwargs):
            return float('nan')

        def list_tasks(self, **kwargs):
            from comfy_execution.utils import get_executing_context
            context = get_executing_context()
            require(worker.plan and worker.plan.job == context.prompt_id)
            page = pool_home.history_page(worker.plan.kling, **kwargs)
            raw = json.dumps(page, ensure_ascii=False)
            return {'ui': {'kling_history': [page], 'text': [raw]}, 'result': (raw, page['next_cursor'])}
    return History


class Worker:
    def __init__(self, queue, state, port):
        self.queue = queue
        self.port = port
        self.epoch = uuid.uuid4().hex
        self.started = time.time()
        self.root = state / 'executions'
        self.root.mkdir(mode=0o700, exist_ok=True)
        require(self.root.resolve(strict=True) == self.root)
        self.marker = self.root / 'current.json'
        self.current = json.loads(self.marker.read_bytes()) if self.marker.exists() else None
        self.guard = asyncio.Lock()
        self.events = deque(maxlen=256)
        self.event_bytes = 0
        self.thread = None
        self.plan = self.handles = None
        get, done = queue.get, queue.task_done

        def take(timeout=None):
            self.thread = threading.current_thread()
            item = get(timeout=timeout)
            if item:
                print('pool_execute', self.port, os.getpid(), item[0][1], flush=True)
            return item

        def complete(item_id, history_result, status, process_item=None):
            with queue.mutex:
                job = queue.currently_running[item_id][1]
            result = dict(job=job, outputs=history_result.get('outputs', {}), meta=history_result.get('meta', {}),
                          status=status._asdict())
            paused = bool(self.plan and self.plan.pending and status.status_str == 'success')
            if paused:
                persist(self.folder(job)/'parked.json', self.plan.stage(self.current['claim']))
                done(item_id, history_result, status, process_item)
                print('pool_parked', self.port, os.getpid(), job, self.plan.prior['round']+1, flush=True)
                return
            # Never transfer raw node inputs, plugin tracebacks or absolute paths on error.
            for event, data in result['status']['messages']:
                if event == 'execution_error':
                    data.update(current_inputs={}, traceback=[])
                    data.pop('am114_details', None)
                    projected = self.plan.project_error(data) if self.plan else None
                    evidence = canvas_114.history_status(result)
                    code = evidence.get('error_code', 'unknown')
                    kind = evidence.get('node_type')
                    if projected:
                        code = projected
                    elif code in provider_client.faults.LOCAL | {'received','persist','arkpoll'}:
                        code = 'unknown'
                    if code == 'unknown' and kind == 'ComfyUI-LLM Split Segments':
                        code = 'segments'
                    if code == 'unknown' and kind in provider_worker.MERGERS:
                        code = 'merge'
                    if code == 'unknown':
                        code = {'Video Preprocess Mask Faces (IMM)': 'imm',
                                'Comfyui-Kling-Wrapper Kling Video History': 'history'}.get(kind,code)
                        message = str(data.get('exception_message',''))[:512]
                        if kind == 'Video Preprocess Process Captions' and any(
                                token in message for token in ('MISSING_ENV','IMS','aliyun','oss_access')):
                            code = 'ims'
                        if kind == 'GoumeiReferencePack' and any(
                                token in message for token in ('出镜者','extra_labels','张参考图','参考图最多')):
                            code = 'reference'
                    exception = str(data.get('exception_type','')).split('.')[-1]
                    if exception not in ('ValueError','TypeError','KeyError','RuntimeError','ImportError',
                                         'FileNotFoundError','PreprocessError','ModuleNotFoundError','AttributeError'):
                        exception = 'other'
                    if code=='unknown' and kind in ('LoadImage','LoadVideo','LoadAudio','TrimAudioDuration'):
                        code = 'localfile' if exception=='FileNotFoundError' else 'localerror'
                    stage, submission, retry = provider_client.faults.disposition(code)
                    data['am114_failure'] = dict(code=code, stage=stage, submission_status=submission, retry_policy=retry)
                    if self.plan and self.plan.calls:
                        data['am114_failure']['prior_calls'] = True
                    print('pool_failure',job,evidence.get('node_id','-'),code,exception,flush=True)
                    if not projected:
                        data['exception_message'] = provider_client.faults.public_message(code)
            try:
                persist(self.folder(job) / 'result.json', result)
            except (ValueError, TypeError, web.HTTPException):
                persist(self.folder(job) / 'result.json', dict(pool_home.error(job, 'result'), job=job))
            done(item_id, history_result, status, process_item)
            print('pool_finished', self.port, os.getpid(), job, status.status_str, flush=True)

        queue.get = take
        queue.task_done = complete

    def checkpoint(self, job, graph):
        require(self.plan and self.plan.job == job)
        if any(n.get('class_type') in provider_client.REMOTE for n in graph.values()):
            return pool_checkpoint.Checkpoint(self.plan)

    def invoke(self, *args, **kwargs):
        require(self.plan is not None)
        return self.plan.invoke(*args, **kwargs)

    def folder(self, job):
        root = self.root / check_id(job)
        require(root.resolve() == root)
        return root

    def status(self):
        current = self.current
        running, pending = self.queue.get_current_queue_volatile()
        active = running[0][1] if running else None
        result = dict(pid=os.getpid(), port=self.port, epoch=self.epoch, started=self.started,
                      thread=bool(self.thread and self.thread.is_alive()), active=active, current=current, phase='idle')
        if current:
            job = current['job']
            if active or pending:
                require(len(running) + len(pending) == 1 and (active or pending[0][1]) == job)
                result['phase'] = 'running' if active else 'submitted'
            elif (self.folder(job) / 'parked.json').is_file():
                result['phase'] = 'parked'
            elif (self.folder(job) / 'result.json').is_file():
                result['phase'] = 'finished'
            else:
                result['phase'] = 'lost'
        elif self.guard.locked():
            result['phase'] = 'transferring'
        else:
            require(not running and not pending)
        return result

    def event(self, sid, event, data):
        if not self.current or sid != 'pool.' + self.current['job']:
            return
        # The main loop emits node=None after *each* local slice. Only Home.finish
        # may clear the employee's progress indicator for the logical prompt.
        if event == 'executing' and isinstance(data, dict) and 'node' in data and data['node'] is None:
            return
        if event != 'preview':
            if (event not in pool_home.PROGRESS or not isinstance(data, dict)
                    or data.get('prompt_id') != self.current['job']):
                return
        raw = json.dumps((event, data), ensure_ascii=False, separators=(',', ':')).encode()
        if len(raw) > 12 << 20:
            return
        while self.events and (self.event_bytes + len(raw) > 14 << 20 or len(self.events) >= 256):
            self.event_bytes -= len(self.events.popleft())
        self.events.append(raw)
        self.event_bytes += len(raw)

    async def accept(self, request, job, claim):
        require(self.current is None and not self.queue.get_tasks_remaining())
        root = self.folder(job)
        root.mkdir(mode=0o700, exist_ok=True)
        for name in ('input', 'output', 'temp', 'private'):
            path = root / name
            path.mkdir(mode=0o700, exist_ok=True)
            require(path.resolve(strict=True) == path)
        require(not (root / 'started').exists() and not (root / 'result.json').exists())
        record = await media.receive(request.content, root, ('input','output','temp'), private=('ret','memo'))
        previous = record.get('replay')
        require(int(request.headers.get('X-Round', '0') if hasattr(request, 'headers') else 0)
                == (previous['round'] if previous else 0))
        require(record.get('job') == job and type(record.get('outputs')) is list)
        business_nodes.check_prompt(record['graph'], root / 'input', record['outputs'])
        self.plan = pool_calls.Plan(job, root, record['graph'], previous)
        self.plan.kling = record.get('kling', [])
        item = (0, job, record['graph'], dict(client_id='pool.' + job, create_time=record['created']),
                record['outputs'], workspace.run_binding(check_id(job)))
        if 'extra_pnginfo' in record:
            item[3]['extra_pnginfo'] = record['extra_pnginfo']
        # An uncertain handoff is reconciled using this marker, never a second queue.put.
        with (root / 'started').open('xb') as f:
            f.write(claim.encode())
        receipt = {'job': job, 'claim': claim}
        persist(self.marker, receipt)
        self.current = receipt
        self.queue.put(item)
        return web.json_response({'job': job})

    async def handle(self, request, op, job, claim):
        require(re.fullmatch('[a-f0-9]{32}', claim))
        async with self.guard:
            if op == 'execute' and request.method == 'POST':
                return await self.accept(request, job, claim)
            require(self.current == {'job': job, 'claim': claim})
            if op == 'events' and request.method == 'GET':
                raw = b'[' + b','.join(self.events) + b']'
                self.events.clear()
                self.event_bytes = 0
                return web.Response(body=raw, content_type='application/json')
            root = self.folder(job)
            phase = self.status()['phase']
            if op == 'stage' and request.method == 'GET' and phase == 'parked':
                data = json.loads((root/'parked.json').read_bytes())
                files = [('private', pool_calls.key(node)+'.req') for node in data['calls']]
                files.extend(('private', pool_calls.key(node)+'.memo') for node in data['cache'])
                # Provider videos are recreated from the original bounded reply, not
                # from a path or a handle issued by a previous process.
                published = self.handles.published(job) if self.handles else set()
                files.extend((k,n) for k,n in media.outputs(root) if k != 'output' or n not in published)
                return await media.send(request, root, files, data, continuation=root)
            if op == 'result' and request.method == 'GET' and phase == 'finished':
                return await media.send(request, root, media.outputs(root), json.loads((root / 'result.json').read_bytes()))
            if op == 'release' and request.method == 'POST' and phase in ('finished', 'lost', 'parked'):
                with self.queue.mutex:
                    self.queue.history.pop(job, None)
                if self.handles:
                    self.handles.drop(job)
                self.plan = None
                self.marker.unlink()
                self.current = None
                self.events.clear()
                self.event_bytes = 0
                if phase in ('finished','parked'):
                    require(root.parent == self.root and root.resolve(strict=True) == root)
                    await asyncio.to_thread(shutil.rmtree, root)
                return web.json_response({})
        raise web.HTTPConflict()


def routing(server, worker):
    send, sync = server.send, server.send_sync
    canvas_events.install(server)
    guarded_send, guarded_sync, guarded_bytes = server.send, server.send_sync, server.send_bytes

    def publish(event, data, sid=None):
        if isinstance(sid, str) and sid.startswith('pool.'):
            return sync(event, data, sid)
        return guarded_sync(event, data, sid)

    async def dispatch(event, data, sid=None):
        if isinstance(sid, str) and sid.startswith('pool.'):
            if isinstance(event, int):
                return await send(event, data, sid)
            return worker.event(sid, event, data)
        return await guarded_send(event, data, sid)

    async def binary(event, data, sid=None):
        if isinstance(sid, str) and sid.startswith('pool.'):
            payload = server.encode_bytes(event, data)
            return worker.event(sid, 'preview', base64.b64encode(payload).decode('ascii'))
        return await guarded_bytes(event, data, sid)

    server.send_sync = publish
    server.send = dispatch
    server.send_bytes = binary


def gate(uid, home, worker):
    @web.middleware
    async def route(request, handler):
        sock = request.transport.get_extra_info('socket')
        if sock.family == socket.AF_INET:
            if request.method == 'GET' and request.path == '/api/prompt':
                return web.json_response({'exec_info': {'queue_remaining': worker.queue.get_tasks_remaining()}})
            raise web.HTTPForbidden()
        if not request.path.startswith('/pool/'):
            return await handler(request)
        if (sock.family != socket.AF_UNIX or 'Authorization' in request.headers or 'Cookie' in request.headers or
                'Content-Encoding' in request.headers or
                struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1] != uid):
            raise web.HTTPForbidden()
        if request.path == '/pool/state' and request.method == 'GET':
            return web.json_response(worker.status())
        match = re.fullmatch(r'/pool/(home|worker)/([a-z]+)/([a-f0-9-]{36})', request.path)
        if not match:
            raise web.HTTPNotFound()
        role, op, job = match.groups()
        check_id(job)
        if role == 'home':
            return await home.handle(request, op, job)
        return await worker.handle(request, op, job, request.headers.get('X-Claim', ''))
    return route


def install(server, args):
    # The normal main.py prompt_worker thread already owns this exact queue. Only
    # presentation and validation use a second, non-executing PromptQueue.
    import execution
    import nodes
    state = Path(os.environ['STATE_DIRECTORY']).resolve(strict=True)
    runtime = Path(os.environ['RUNTIME_DIRECTORY'])
    gateway_uid = int(os.environ['CANVAS_GATEWAY_UID'])
    dispatcher_uid = int(os.environ['AM114_DISPATCH_UID'])
    require(args.cache_none and args.listen == '127.0.0.1' and 8180 <= args.port <= 8187
            and args.max_concurrent_workflows == 1 and gateway_uid != dispatcher_uid)
    # Fail startup on incomplete deployments, before advertising a healthy worker.
    import inspect
    inspect.signature(business_nodes.check_prompt).bind({}, state, [])
    inspect.signature(media.inputs).bind({}, state, [])
    inspect.signature(provider_client.wire.text).bind('', field='prompt')
    require(pool_calls.call_id('1', 0, 0) == '1')
    business_nodes.install(nodes)
    from am_pool import checkpoint
    worker = Worker(server.prompt_queue, state, args.port)
    checkpoint.register_checkpoint_factory(worker.checkpoint)
    worker.handles = provider_worker.install(nodes.NODE_CLASS_MAPPINGS, provider_client.enabled(), deferred=worker.invoke)
    registry = nodes.NODE_CLASS_MAPPINGS
    if pool_home.HISTORY in registry:
        registry[pool_home.HISTORY] = history_adapter(registry[pool_home.HISTORY], worker)
    worker.thread, = (t for t in threading.enumerate() if t.name.endswith(' (prompt_worker)'))
    server.prompt_queue = execution.PromptQueue(server)
    workspace.install(server, state)
    home = pool_home.Home(server, state)
    server.app.middlewares.insert(0, business_nodes.business)
    routing(server, worker)
    server.app.middlewares.insert(0, canvas_114.guard(gateway_uid, state/'input', server.prompt_queue, canvas_media, workspace))
    server.app.middlewares.insert(0, gate(dispatcher_uid, home, worker))
    Image.MAX_IMAGE_PIXELS = canvas_media.MAX_PIXELS

    async def listen(addresses, call_on_start=None, verbose=True):
        require(list(addresses) == [('127.0.0.1', args.port)])
        runner = web.AppRunner(server.app, access_log=None)
        await runner.setup()
        server.address, server.port = addresses[0]
        await web.TCPSite(runner, server.address, server.port).start()
        endpoint = runtime / 'editor.sock'
        await web.UnixSite(runner, str(endpoint)).start()
        for path, mode in ((runtime, '--x'), (endpoint, 'rw-')):
            subprocess.run(['/usr/bin/setfacl', '-m', f'u:{gateway_uid}:{mode},u:{dispatcher_uid}:{mode}', str(path)], check=True)
        print('pool_ready', server.port, os.getpid(), flush=True)

    server.start_multi_address = listen
