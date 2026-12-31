"""Keep validated prompts, media, history and websocket ownership on the account's home shard."""
import asyncio
import base64
from contextlib import closing
import heapq
import json
import sqlite3
import time
import uuid

from aiohttp import web

if __package__:
    from . import canvas_114, pool_calls, canvas_workspace as workspace, pool_media as media
else:
    import canvas_114
    import pool_calls
    import canvas_workspace as workspace
    import pool_media as media

PROGRESS = ('execution_start', 'execution_cached', 'executing', 'progress', 'progress_state')
TERMINAL = ('execution_success', 'execution_error', 'execution_interrupted')


def require(ok):
    if not ok:
        raise web.HTTPConflict()


def check_id(job):
    try:
        require(type(job) is str and str(uuid.UUID(job, version=4)) == job)
    except ValueError:
        raise web.HTTPBadRequest() from None
    return job.replace('-', '')


def error(job, code):
    now = int(time.time() * 1000)
    message = {'prompt_id': job, 'timestamp': now, 'exception_type': 'RuntimeError',
               'node_id': '', 'node_type': '', 'executed': [], 'current_inputs': {}, 'current_outputs': [],
               'traceback': [], 'exception_message': pool_calls.rpc.faults.public_message(code)}
    return {'outputs': {}, 'meta': {}, 'status': {'completed': False, 'status_str': 'error',
            'messages': [['execution_error', message]]}}


HISTORY = 'Comfyui-Kling-Wrapper Kling Video History'


def history_page(rows, status, days, limit, cursor, task_ids):
    require(status in ('all', 'submitted', 'processing', 'succeeded', 'failed'))
    require(type(days) is int and 1 <= days <= 30 and type(limit) is int and 1 <= limit <= 500)
    require(type(cursor) is str and type(task_ids) is str and len(task_ids) <= 65536)
    ids = {v.strip() for v in task_ids.split(',') if v.strip()}
    cutoff = int((time.time() - days * 86400) * 1000)
    tasks = [r for r in rows if r['create_time'] >= cutoff and (status == 'all' or r['status'] == status)
             and (not ids or r['id'] in ids or r['prompt_id'] in ids)]
    start = 0
    if cursor:
        start = next((i+1 for i, r in enumerate(tasks) if r['id'] == cursor), len(tasks))
    page = tasks[start:start+limit]
    return dict(tasks=page, next_cursor=page[-1]['id'] if start+limit < len(tasks) else '',
                notice='114 本人工作区近 30 天的可灵交付记录，编号为平台任务及节点号。云端状态请另行核对。')


class Home:
    def __init__(self, server, state):
        self.server = server
        self.state = state
        self.queue = server.prompt_queue
        self.ledger = pool_calls.Ledger(state)
        self.queue.waiting_rounds = {}
        self.path = state / 'pending.sqlite3'
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS pending (job TEXT PRIMARY KEY, token TEXT, item TEXT, receipt TEXT, at REAL)')
            db.execute('CREATE TABLE IF NOT EXISTS kling(job TEXT,node TEXT,kind TEXT,status TEXT,token TEXT NOT NULL,'
                       'at REAL,PRIMARY KEY(job,node))')
            db.execute('CREATE INDEX IF NOT EXISTS kling_owner ON kling(token,at)')
            db.execute('DELETE FROM kling WHERE at<?', (time.time()-30*86400,))
            db.execute('DELETE FROM pending WHERE receipt IS NOT NULL AND at<?', (time.time() - 86400,))
            for token, raw in db.execute('SELECT token,item FROM pending WHERE item IS NOT NULL ORDER BY at'):
                with workspace.context(token):
                    self.queue.put(tuple(json.loads(raw)))
        self.original_put = self.queue.put
        self.queue.put = self.enqueue

    def enqueue(self, item):
        check_id(item[1])
        require(len(item) == 6 and not item[5])
        # Only the cleaned six-field tuple is persisted while delivery is pending. Bindings
        # are reconstructed locally and are never transferred to an execution instance.
        raw = json.dumps(item, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('INSERT INTO pending VALUES(?,?,?,NULL,?)', (item[1], workspace.current(), raw, time.time()))
            self.original_put(item)

    def record_kling(self, job, state):
        rows = []
        for node, name in state['calls'].items():
            if not name.startswith('Comfyui-Kling-Wrapper '):
                continue
            status = ('processing' if node in state['pending'] else
                      'failed' if node in state['errors'] else 'succeeded')
            rows.append((job, node, name, status, job))
        if rows:
            with closing(sqlite3.connect(self.path)) as db, db:
                db.executemany('INSERT INTO kling(job,node,kind,status,token,at) '
                               'SELECT ?,?,?,?,token,at FROM pending WHERE job=? AND token IS NOT NULL '
                               'ON CONFLICT(job,node) DO UPDATE SET status=excluded.status', rows)

    def kling_rows(self, job):
        token = workspace.owner(job)
        require(token is not None)
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute('SELECT job,node,kind,status,at FROM kling WHERE token=? AND at>=? '
                              'ORDER BY at DESC,job,node LIMIT 5000', (token, time.time()-30*86400))
            return [dict(id=f'114-{prompt}-{node}', prompt_id=prompt, node_type=name, status=status,
                         create_time=int(at*1000), source='114') for prompt,node,name,status,at in rows]

    def receipt(self, job):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT receipt FROM pending WHERE job=?', (job,)).fetchone()
        if row and row[0]:
            return json.loads(row[0])

    def start(self, job):
        q = self.queue
        with q.mutex:
            for key, item in q.currently_running.items():
                if item[1] == job:
                    return key, item
            for index, item in enumerate(q.queue):
                if item[1] == job:
                    q.queue.pop(index)
                    heapq.heapify(q.queue)
                    key = q.task_counter
                    q.task_counter += 1
                    q.currently_running[key] = item
                    self.server.queue_updated()
                    return key, item
        raise web.HTTPNotFound()

    def root(self, job):
        token = workspace.owner(job)
        require(token is not None)
        if workspace.native_media.enabled():
            return workspace.native_media.Account(token)
        root = self.state / 'workspaces' / token
        require(root.resolve(strict=True) == root)
        for kind in ('input', 'output', 'temp'):
            folder = root / kind
            folder.mkdir(mode=0o700, exist_ok=True)
            require(folder.resolve(strict=True) == folder)
        return root

    async def export(self, request, job):
        _, item = self.start(job)
        root = self.root(job)
        files = await asyncio.to_thread(media.inputs, item[2], root / 'input', item[4])
        generation = int(request.headers.get('X-Round', '0'))
        previous, extra = self.ledger.export(job, generation)
        continuation = self.ledger.path(job) if previous else None
        if previous:
            files.extend(extra)
            files.extend(media.outputs(continuation))
            self.queue.waiting_rounds.pop(job, None)
        # Never pass the real websocket ID, workspace identifier or credentials.
        payload = dict(job=job, graph=item[2], outputs=item[4], created=item[3]['create_time'])
        if 'extra_pnginfo' in item[3]:
            payload['extra_pnginfo'] = item[3]['extra_pnginfo']
        if any(n.get('class_type') == HISTORY for n in item[2].values()):
            payload['kling'] = self.kling_rows(job)
        payload['replay'] = previous
        return await media.send(request, root, files, payload, continuation=continuation)

    async def progress(self, request, job):
        _, item = self.start(job)
        sid = item[5].get('client_id')
        if not sid or sid not in self.server.sockets:
            await request.release()
            return web.json_response({})
        require(sid.startswith(workspace.owner(job) + '_'))
        rows = await request.json()
        require(type(rows) is list and len(rows) <= 256)
        for event, data in rows:
            if event == 'preview' and type(data) is str and len(data) <= 12 << 20:
                target = self.server.sockets.get(sid)
                if target is not None:
                    await target.send_bytes(base64.b64decode(data, validate=True))
            elif event in PROGRESS and isinstance(data, dict) and data.get('prompt_id') == job:
                self.server.send_sync(event, data, sid)
        return web.json_response({})

    def finish(self, job, data, output_prefix=None):
        key, item = self.start(job)
        sid = item[5].get('client_id')
        status = data['status']
        require(status['status_str'] in ('error', 'success'))
        for _, message in status['messages']:
            require(message.get('prompt_id') == job)
        result = dict(outputs=media.published(data['outputs'], check_id(job), output_prefix), meta=data.get('meta', {}))
        receipt = canvas_114.history_status({'status': status})
        with closing(sqlite3.connect(self.path)) as db, db:
            changed = db.execute('UPDATE pending SET item=NULL,token=NULL,receipt=?,at=? WHERE job=? AND item IS NOT NULL',
                                 (json.dumps(receipt), time.time(), job))
            require(changed.rowcount == 1)
            if workspace.native_media.enabled():
                # Same transaction as the delivery receipt. Never persist sensitive slot 5.
                record = dict(prompt=item[:5], status=status, **result)
                db.execute('INSERT INTO media_history VALUES(?,?,?)',
                           (job, workspace.owner(job), json.dumps(record, allow_nan=False)))
            self.queue.task_done(key, result, self.queue.ExecutionStatus(**status), process_item=lambda p: p[:5])
        if sid:
            require(sid.startswith(workspace.owner(job) + '_'))
            for node, value in result['outputs'].items():
                meta = result['meta'].get(node, {})
                self.server.send_sync('executed', dict(prompt_id=job, node=node, output=value,
                                      display_node=meta.get('display_node', node)), sid)
            for event, message in status['messages']:
                if event in TERMINAL:
                    self.server.send_sync(event, message, sid)
            self.server.send_sync('executing', {'node': None, 'prompt_id': job}, sid)
        self.queue.waiting_rounds.pop(job, None)
        return receipt

    async def handle(self, request, op, job):
        if op == 'export' and request.method == 'GET':
            return await self.export(request, job)
        if op == 'receipt' and request.method == 'GET':
            return web.json_response({'receipt': self.receipt(job)})
        require(request.method == 'POST')
        if op == 'progress':
            return await self.progress(request, job)
        receipt = self.receipt(job)
        if receipt:
            await request.release()
            return web.json_response(receipt)
        if op == 'cancel':
            require(job not in self.queue.waiting_rounds)
            data = error(job, 'unknown')
            data['status']['messages'] = [['execution_interrupted', dict(prompt_id=job, timestamp=int(time.time()*1000))]]
            return web.json_response(self.finish(job, data))
        if op in ('stage','advance'):
            claim = request.headers.get('X-Claim', '')
            _, item = self.start(job)
            if op == 'stage':
                root = self.ledger.create(job)
                data = await media.receive(request.content, root, ('output','temp'), private=('req','memo'), durable=True)
                generation = self.ledger.stage(job, claim, item[2], data)
                if any(v.startswith('Comfyui-Kling-Wrapper ') for v in data['calls'].values()):
                    self.record_kling(job, self.ledger.load(job))
                return web.json_response({'round': generation})
            status = self.ledger.advance(job, claim)
            if status['ready']:
                self.record_kling(job, self.ledger.load(job))
            if self.queue.waiting_rounds.get(job) != status['round']:
                self.queue.waiting_rounds[job] = status['round']
                sid = item[5].get('client_id')
                if sid and sid.startswith(workspace.owner(job) + '_'):
                    self.server.send_sync('execution_waiting', dict(prompt_id=job, wait_round=status['round']), sid)
            return web.json_response(status)
        output_prefix = None
        if op == 'deliver':
            root = self.root(job)
            if workspace.native_media.enabled():
                output_prefix = root.prefix(workspace.native_media.day(time.time()), check_id(job))
            data = await media.receive(request.content, root, ('temp', 'output'), prefix=[check_id(job)],
                                       output_prefix=output_prefix, durable=True)
            require(data.get('job') == job)
        elif op == 'failed':
            data = error(job, 'unknown')
        else:
            raise web.HTTPNotFound()
        receipt = self.finish(job, data, "/".join(output_prefix) if output_prefix else None)
        await asyncio.to_thread(self.ledger.discard, job)
        return web.json_response(receipt)
