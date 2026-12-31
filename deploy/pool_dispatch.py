"""Single-host fair dispatch for 114. Only job IDs and routing metadata enter scheduler.sqlite3."""
import asyncio
import http.client
import shutil
from contextlib import closing, suppress
import json
import logging
import os
from pathlib import Path
import re
import socket
import sqlite3
import struct
import time
import uuid

import aiohttp
from aiohttp import web

PORTS = tuple(range(8180, 8188))
LOCAL = 'http://localhost'
TERMINAL = ('completed', 'failed', 'cancelled', 'worker_lost')
LOG = logging.getLogger('am114.dispatch')
RETRY = (aiohttp.ClientError, OSError, asyncio.TimeoutError, sqlite3.Error, ValueError, RuntimeError)


def check(ok):
    if not ok:
        raise ValueError('Invalid pool response')


def valid_job(job):
    return type(job) is str and str(uuid.UUID(job, version=4)) == job


def home_port(row):
    item = json.loads(row['payload'])
    slot = item[3]['home']
    check(item[1] == row['prompt_id'] and type(slot) is int and slot in range(1, 9))
    return 8179 + slot


def diagnostics(job, receipt):
    fields = {'job': job}
    for key, pattern in (('node_id', r'[0-9]{1,8}(?::[0-9]{1,8}){0,5}'),
                         ('error_code', r'[a-z]{1,16}'), ('node_type', r'[a-zA-Z0-9 _.()\[\]-]{1,96}')):
        value = receipt.get(key)
        if type(value) is str and re.fullmatch(pattern, value):
            fields[key] = value
    details = receipt.get('details')
    if type(details) is dict and fields.get('error_code') in ('tensorlimit','wantotal','refvideo','refaudio','refimages','promptlimit'):
        keys = ('actual','limit','output') if fields['error_code']=='wantotal' else ('actual','limit')
        if fields['error_code']=='tensorlimit' and 'count' in details:
            keys += ('count', 'width', 'height', 'channels')
        if all(type(details.get(k)) is int and 0<=details[k]<=100000000 for k in keys):
            fields['details'] = {k:details[k] for k in keys}
    return 'pool.v1 ' + json.dumps(fields, separators=(',', ':'))


def admit(store, job, owner, slot, exempt, source='web'):
    check(source == 'web' or source == 'api' and not exempt and not str(owner).startswith('editor:'))
    check(valid_job(job) and type(slot) is int and slot in range(1, 9) and type(exempt) is bool)
    check(type(owner) is str and 0 < len(owner) <= 256 and owner.strip() == owner and '\0' not in owner)
    check(not exempt or owner.startswith('editor:') and valid_job(owner[7:]))
    item = (0, job, {}, {'home': slot}, [], {})
    try:
        store.enqueue(item, owner, 443, concurrency_exempt=exempt, resource_class='api', request_source=source)
    except sqlite3.IntegrityError:
        row = store.get_job(job)
        check(row and row['owner_id'] == owner and home_port(row) == 8179 + slot
              and row['request_source'] == source and row['ingress_port'] == 443)


def cancel_fresh(store, job, owner):
    # Only an unclaimed first run. A resumed item can already have a paid receipt.
    with closing(store._connect()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute("""SELECT * FROM scheduler_jobs WHERE prompt_id=? AND owner_id=?
            AND ingress_port=443 AND request_source='api' AND wait_round=0 AND started_at IS NULL
            AND status IN ('queued','cancelled')""", (job,owner)).fetchone()
        if not row:
            return None
        if row['status']=='queued':
            db.execute("UPDATE scheduler_jobs SET status='cancelled',finished_at=? WHERE prompt_id=?", (time.time(),job))
            db.execute('INSERT INTO employee_cancel VALUES(?,?)', (job,home_port(row)))
        return home_port(row)


def cancel_queue(store, done=None):
    with closing(store._connect()) as db:
        if done:
            db.execute('DELETE FROM employee_cancel WHERE job=?', (done,))
        return db.execute('SELECT job,port FROM employee_cancel LIMIT 8').fetchall()


def enroll(store, port, state):
    store.register_worker(port, state['pid'], 'api', worker_epoch=state['epoch'], started_at=state['started'])
    # Registration performs loss reconciliation. Don't expire a paid task just because
    # the dispatcher itself restarted or control traffic was temporarily stalled.
    store.heartbeat(port, state['pid'], 86400, 'api', worker_epoch=state['epoch'], job_refresh_seconds=10)


class PolicyConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(.35)
        self.sock.connect('/run/am114-admission-test/gate.sock' if os.getenv('AM114_ACCEPTANCE')=='1'
                          else '/run/am114-admission/gate.sock')
        check(peer(self.sock)[1] == os.geteuid())


def claim_rules():
    with closing(PolicyConnection('localhost')) as conn:
        conn.request('POST', '/claim', body=b'{}', headers={'Content-Type':'application/json'})
        response = conn.getresponse()
        check(response.status == 200)
        return json.loads(response.read(65536))


class PoolGuard:
    """Fetch pressure before taking the queue writer. No RPC under SQLite locks."""
    def __init__(self, store, capacity, read=claim_rules):
        self.possible_upload = store.possible_pool_upload
        self.capacity, self.read = capacity, read
        self.root = Path(store.database).parent
        self.locked = False
        self.rules = None
        self.next_try = 0
        self.delivery = 1
        with closing(store._connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS scheduler_disk_reservations(
                    prompt_id TEXT PRIMARY KEY, remaining INTEGER NOT NULL,
                    inflight INTEGER NOT NULL DEFAULT 0, write_kind TEXT);
                CREATE TRIGGER IF NOT EXISTS release_employee_disk AFTER UPDATE OF status ON scheduler_jobs
                WHEN NEW.ingress_port=443 AND NEW.request_source='api'
                     AND NEW.status IN ('completed','failed','cancelled','worker_lost') BEGIN
                    DELETE FROM scheduler_disk_reservations WHERE prompt_id=NEW.prompt_id;
                END;
                INSERT OR IGNORE INTO scheduler_disk_reservations(prompt_id,remaining)
                    SELECT prompt_id,9663676416 FROM scheduler_jobs WHERE ingress_port=443 AND request_source='api'
                    AND (status IN ('running','waiting') OR (status='queued' AND wait_round>0));
            """)
        store.pool_guard = self

    def refresh(self, store):
        self.rules = None
        if time.monotonic() < self.next_try:
            return
        with closing(store._connect()) as db:
            if not db.execute("SELECT 1 FROM scheduler_jobs WHERE status='queued' AND ingress_port=443 "
                              "AND request_source='api' LIMIT 1").fetchone():
                return
        try:
            self.rules = self.read()
            self.delivery = self.rules['config']['delivery']
        except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError):
            self.rules = None
            self.next_try = time.monotonic()+1
            LOG.warning('Employee admission unavailable, holding new API claims')

    def allow(self, db, job, now):
        if not self.locked:
            return False
        rules = self.rules
        resume = bool(job['wait_round'])
        try:
            if not rules or not 0 <= now-rules['at'] < rules['ttl']:
                # No new claims without current evidence. A parked execution already
                # holds its disk reservation and may recover one at a time.
                if not resume or self.possible_upload(now):
                    return False
                rules = dict(config=dict(workers=4,running=1,user_tasks=1,tasks=1,
                                         web_uploads=1,heavy=1),uploads=0,web=0)
            c = rules['config']
            if not resume and rules['stop']:
                return False
            if not self.capacity(db, job['owner_id'], c, now, rules['uploads'], rules['web'], pool=True, resume=resume):
                return False
            # MAX_TOTAL (8 GiB) plus metadata. Hold through external waits until terminal commit.
            pid = job['prompt_id']
            gib = 1 << 30
            other = db.execute('SELECT coalesce(sum(remaining),0) FROM scheduler_disk_reservations '
                               'WHERE prompt_id<>?', (pid,)).fetchone()[0]
            reservation = 9*gib
            if shutil.disk_usage(self.root).free-other-reservation <= (10 if resume else c['disk'])*gib:
                db.execute("UPDATE scheduler_jobs SET disk_wait='磁盘空间不足，等待释放空间' WHERE prompt_id=?", (pid,))
                return False
            db.execute('INSERT OR IGNORE INTO scheduler_disk_reservations(prompt_id,remaining) VALUES(?,?)', (pid,reservation))
            db.execute('UPDATE scheduler_jobs SET disk_wait=NULL WHERE prompt_id=?', (pid,))
            return True
        except (KeyError, TypeError, ValueError, OSError):
            return False


def next_job(store, ready, cursor):
    guard = getattr(store,'pool_guard',None)
    if guard is None:
        return claim_next(store,ready,cursor)
    with store.admission_lock() as locked:
        guard.locked = locked
        try:
            if locked:
                guard.refresh(store)
            return claim_next(store,ready,cursor)
        finally:
            guard.locked = False


def claim_next(store, ready, cursor):
    for offset in range(len(PORTS)):
        port = PORTS[(cursor + offset) % len(PORTS)]
        if port not in ready:
            continue
        current = ready[port]
        # Dynamic quotas cover running executions, even when pressure stops borrowing.
        # Explicitly reverting to the fixed policy restores its in-flight quota.
        result = store.claim(port, current['pid'], 'api', worker_epoch=current['epoch'],
                             with_claim=True, respect_draining=True, count_inflight=not store.dynamic.enabled)
        if result:
            (item, claim) = result
            return port, item[1], claim, 8179 + item[3]['home']


def snapshot(store):
    with closing(store._connect()) as db:
        db.execute('BEGIN')
        active = {r['worker_port']: dict(r) for r in db.execute("SELECT prompt_id,worker_port,worker_epoch,claim_id,payload "
                  "FROM scheduler_jobs WHERE status='running'")}
        pending = bool(db.execute("SELECT 1 FROM scheduler_jobs WHERE status='queued' LIMIT 1").fetchone())
    return active, pending


def suspended(store):
    with closing(store._connect()) as db:
        return [dict(row) for row in db.execute(
            "SELECT prompt_id,claim_id,payload,wait_round,worker_port FROM scheduler_jobs "
            "WHERE status='waiting' AND ingress_port=443 ORDER BY sequence")]


def peer(sock):
    return struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[:2]


class LocalConnector(aiohttp.UnixConnector):
    def __init__(self, path, uid):
        super().__init__(path=str(path), limit=32)
        self.uid = uid
        self.pid = None

    async def _create_connection(self, req, traces, timeout):
        connection = await super()._create_connection(req, traces, timeout)
        pid, uid = peer(connection.transport.get_extra_info('socket'))
        if uid != self.uid:
            connection.close()
            raise PermissionError('Unexpected service identity')
        self.pid = pid
        return connection


async def read(response, limit=4096):
    response.raise_for_status()
    check(response.status == 200 and response.content_type == 'application/json'
          and 0 < (response.content_length or 0) <= limit)
    return await response.json()


async def paced(stream,rate):
    due = time.monotonic()
    async for block in stream:
        due = max(due,time.monotonic()) + len(block)/rate
        await asyncio.sleep(max(0,due-time.monotonic()))
        yield block


class Dispatch:
    def __init__(self, store, endpoints):
        self.store = store
        self.endpoints = endpoints
        self.clients = {}
        self.busy = {}
        self.advancing = {}
        self.kick = asyncio.Event()
        self.cursor = 0
        self.heartbeats = {}
        self.errors = {}

    async def call(self, port, path, *, post=False, claim='', body=None, limit=4096):
        headers = {'X-Claim': claim} if claim else {}
        if body is not None:
            headers['Content-Type'] = 'application/json'
        async with self.clients[port].request('POST' if post else 'GET', LOCAL+'/pool/'+path,
                headers=headers, data=body, allow_redirects=False) as response:
            return await read(response, limit)

    async def state(self, port):
        state = await self.call(port, 'state')
        check(state['port'] == port and state['pid'] == self.clients[port].connector.pid
              and state['phase'] in ('idle', 'submitted', 'running', 'transferring', 'finished', 'lost', 'parked')
              and re.fullmatch('[0-9a-f]{32}', state['epoch']))
        return state

    async def relay(self, src, dest, first, last, claim, generation=0):
        guard = getattr(self.store,'pool_guard',None)
        rate = 0
        if guard and first.startswith('worker/result/'):
            row = await asyncio.to_thread(self.store.get_job,first.split('/')[-1])
            if row['request_source']=='api':
                with suppress(OSError,http.client.HTTPException,ValueError,KeyError,TypeError):
                    guard.delivery = (await asyncio.to_thread(guard.read))['config']['delivery']
                rate = guard.delivery << 20
        timeout = aiohttp.ClientTimeout(total=600+((9<<30)/rate if rate else 0), connect=6, sock_read=90)
        headers = {'X-Claim': claim, 'X-Round': str(generation)}
        async with self.clients[src].get(LOCAL+'/pool/'+first, headers=headers,
                allow_redirects=False, timeout=timeout) as incoming:
            incoming.raise_for_status()
            size = incoming.content_length
            check(incoming.content_type == 'application/octet-stream' and 4 < (size or 0) < 9 << 30)
            headers['Content-Length'] = str(size)
            stream = incoming.content.iter_chunked(256 << 10)
            if rate:
                stream = paced(stream,rate)
            async with self.clients[dest].post(LOCAL+'/pool/'+last, headers=headers,
                    allow_redirects=False, data=stream, timeout=timeout) as response:
                return await read(response)

    async def progress(self, port, job, claim, home):
        async with self.clients[port].get(LOCAL+'/pool/worker/events/'+job,
                headers={'X-Claim': claim}, allow_redirects=False) as response:
            response.raise_for_status()
            check(0 < (response.content_length or 0) <= 16 << 20)
            body = await response.read()
        if body != b'[]':
            await self.call(home, 'home/progress/'+job, post=True, body=body)

    async def settle(self, port, job, claim, home, *, fresh):
        # tick() reads running jobs before awaiting worker state. Another settle
        # may park and release this claim in between. Never report home/failed
        # against a waiting job or one already running on a different worker.
        current = await asyncio.to_thread(self.store.get_job, job)
        if not (current and current['status'] == 'running' and current['claim_id'] == claim
                and current['worker_port'] == port and home_port(current) == home):
            if fresh:
                raise ValueError('Invalid execution claim')
            return
        if fresh:
            # Only the process that won the SQLite transaction can export a job.
            await self.relay(home, port, 'home/export/'+job, 'worker/execute/'+job, claim,
                             generation=current['wait_round'] or 0)
        while True:
            state = await self.state(port)
            if state['phase'] == 'transferring':
                await asyncio.sleep(.25)
                continue
            if state['current'] is not None:
                check(state['current'] == {'job': job, 'claim': claim})
                with suppress(aiohttp.ClientError, OSError, asyncio.TimeoutError):
                    await self.progress(port, job, claim, home)
            if state['phase'] in ('submitted', 'running'):
                await asyncio.sleep(.35)
                continue
            if state['phase'] == 'parked':
                # Stage is idempotent. No external request can start until the durable
                # journal and SQLite suspension both succeed, in that order.
                staged = await self.relay(port, home, 'worker/stage/'+job, 'home/stage/'+job, claim)
                current = await asyncio.to_thread(self.store.get_job, job)
                check(staged['round'] == (current['wait_round'] or 0)+1)
                await asyncio.to_thread(self.store.suspend, job, port, claim_id=claim, keep_last_port=True)
                await self.call(port, 'worker/release/'+job, post=True, claim=claim)
                LOG.info('waiting %s %d round %d', job, port, staged['round'])
                return
            receipt = (await self.call(home, 'home/receipt/'+job))['receipt']
            if not receipt:
                if state['phase'] == 'finished':
                    receipt = await self.relay(port, home, 'worker/result/'+job, 'home/deliver/'+job, claim)
                else:
                    receipt = await self.call(home, 'home/failed/'+job, post=True)
            status = receipt['status']
            check(status in ('completed', 'cancelled', 'failed'))
            changed = await asyncio.to_thread(self.store.complete, job, port, status == 'completed',
                    diagnostics(job, receipt) if status == 'failed' else '',
                    claim_id=claim, interrupted=status == 'cancelled', writer_wait=3)
            check(changed)
            if state['current']:
                await self.call(port, 'worker/release/'+job, post=True, claim=claim)
            LOG.info('settled %s %d %s', job, port, status)
            return

    def schedule(self, port, job, claim, home, *, fresh):
        check(port not in self.busy and valid_job(job) and home in PORTS)
        task = asyncio.create_task(self.settle(port, job, claim, home, fresh=fresh))
        self.busy[port] = task

        def done(result):
            self.busy.pop(port, None)
            if result.cancelled():
                return
            exc = result.exception()
            if exc is not None:
                self.warning(port, exc)
                asyncio.get_running_loop().call_later(1, self.kick.set)
            else:
                self.kick.set()
        task.add_done_callback(done)

    def warning(self, port, exc):
        if time.monotonic() >= self.errors.get(port, 0):
            LOG.warning('Reconcile %s deferred (%s)', port, type(exc).__name__)
            self.errors[port] = time.monotonic() + 15

    async def inspect(self, port, active):
        try:
            state = await self.state(port)
            row = active.get(port)
            if row and port not in self.busy:
                self.schedule(port, row['prompt_id'], row['claim_id'], home_port(row), fresh=False)
            if not row and state['current'] and port not in self.busy:
                # A crash after DB commit but before release leaves a harmless delivery receipt.
                job, claim = state['current']['job'], state['current']['claim']
                terminal = await asyncio.to_thread(self.store.get_job, job)
                released = (terminal and state['phase'] == 'parked' and terminal['wait_round']
                            and (terminal['status'] in ('waiting','queued') or terminal['claim_id'] != claim))
                check(released or terminal and terminal['status'] in TERMINAL and terminal['claim_id'] == claim
                      and terminal['worker_port'] == port and state['phase'] in ('finished', 'lost'))
                await self.call(port, 'worker/release/'+job, post=True, claim=claim)
                return
            if row and row['worker_epoch'] != state['epoch']:
                return  # close the outstanding claim using the original fence before changing registration
            if not state['thread']:
                raise RuntimeError('ComfyUI execution thread is unavailable')
            epoch, stamp = self.heartbeats.get(port, (None, 0))
            if epoch != state['epoch'] or time.monotonic() - stamp >= 3:
                await asyncio.to_thread(enroll, self.store, port, state)
                self.heartbeats[port] = (state['epoch'], time.monotonic())
            if not row and state['phase'] == 'idle' and port not in self.busy:
                return state
        except RETRY as exc:
            self.warning(port, exc)

    async def advance(self, row):
        job, generation = row['prompt_id'], row['wait_round']
        try:
            status = await self.call(home_port(row), 'home/advance/'+job, post=True, claim=row['claim_id'])
            check(status['round'] == generation and type(status['ready']) is bool)
            if status['ready'] and await asyncio.to_thread(self.store.resume, job, expected_round=generation):
                LOG.info('resume %s round %d', job, generation)
                self.kick.set()
        except (KeyError, TypeError, *RETRY) as exc:
            self.warning('waiting '+job, exc)
        finally:
            self.advancing.pop(job, None)

    async def cancel_home(self, job, port):
        result = await self.call(port, 'home/cancel/'+job, post=True)
        check(result.get('status') == 'cancelled')
        await asyncio.to_thread(cancel_queue, self.store, job)

    async def cancellations(self):
        while True:
            await asyncio.sleep(3)
            try:
                for job, port in await asyncio.to_thread(cancel_queue, self.store):
                    try:
                        await asyncio.wait_for(self.cancel_home(job,port), 6)
                    except RETRY as exc:
                        self.warning('cancel '+job, exc)
            except RETRY as exc:
                self.warning('cancel', exc)

    async def tick(self):
        active, pending = await asyncio.to_thread(snapshot, self.store)
        observed = await asyncio.gather(*(self.inspect(p, active) for p in PORTS))
        ready = {p: s for p, s in zip(PORTS, observed) if s and p not in self.busy}
        for row in await asyncio.to_thread(suspended, self.store):
            job = row['prompt_id']
            if job not in self.advancing:
                self.advancing[job] = asyncio.create_task(self.advance(row))
        while ready and pending:
            job = await asyncio.to_thread(next_job, self.store, ready, self.cursor)
            if not job:
                break
            port = job[0]
            self.cursor = (PORTS.index(port) + 1) % len(PORTS)
            ready.pop(port)
            self.schedule(*job, fresh=True)

    async def run(self):
        while True:
            self.kick.clear()
            try:
                await self.tick()
            except (KeyError, TypeError, *RETRY) as exc:
                self.warning('scheduler', exc)
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.kick.wait(), 1.5)

    async def lifecycle(self, app):
        self.clients = {port: aiohttp.ClientSession(connector=LocalConnector(path, uid),
            timeout=aiohttp.ClientTimeout(total=8), auto_decompress=False, cookie_jar=aiohttp.DummyCookieJar())
            for port, (path, uid) in self.endpoints.items()}
        main = asyncio.create_task(self.run())
        try:
            yield
        finally:
            main.cancel()
            await asyncio.gather(main, return_exceptions=True)
            tasks = [*self.busy.values(), *self.advancing.values()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.gather(*(client.close() for client in self.clients.values()))


def application(store, endpoints, gateway_uid):
    dispatch = Dispatch(store, endpoints)
    app = web.Application(client_max_size=2048)
    app.cleanup_ctx.append(dispatch.lifecycle)

    async def submit(request):
        sock = request.transport.get_extra_info('socket')
        if (sock.family != socket.AF_UNIX or peer(sock)[1] != gateway_uid or request.query_string or
                any(k in request.headers for k in ('Authorization', 'Cookie', 'Content-Encoding'))):
            raise web.HTTPForbidden()
        try:
            data = await request.json()
            if request.path == '/cancel':
                check(type(data) is dict and set(data)=={'job','owner'} and valid_job(data['job']))
                check(type(data['owner']) is str and bool(data['owner']))
                port = await asyncio.to_thread(cancel_fresh, store, **data)
                if not port:
                    raise web.HTTPConflict()
                await dispatch.cancel_home(data['job'], port)
                return web.json_response({'job':data['job']})
            check(type(data) is dict and set(data) in ({'job','owner','slot','exempt'},
                                                       {'job','owner','slot','exempt','source'}))
            await asyncio.to_thread(admit, store, **data)
        except (ValueError, TypeError):
            raise web.HTTPBadRequest() from None
        dispatch.kick.set()
        return web.json_response({'job': data['job']})
    async def cancellation_loop(app):
        with closing(store._connect()) as db:
            db.execute('CREATE TABLE IF NOT EXISTS employee_cancel(job TEXT PRIMARY KEY, port INTEGER)')
        task = asyncio.create_task(dispatch.cancellations())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    app.cleanup_ctx.append(cancellation_loop)
    app.router.add_post('/cancel', submit)
    app.router.add_post('/enqueue', submit)
    return app


if __name__ == '__main__':
    import pwd
    import subprocess
    from scheduler_store import SchedulerStore, scheduler_options_114, direct_capacity
    logging.basicConfig(level=logging.INFO, format='%(message)s')
    trial = os.getenv('AM114_ACCEPTANCE') == '1'
    prefix = '/run/am114-pool-test-' if trial else '/run/am114-canvas-'
    endpoints = {p: (prefix+str(p-8179)+'/editor.sock', pwd.getpwnam('amcanvas'+str(9 if trial else p-8179)).pw_uid)
                 for p in PORTS}
    gateway_uid = pwd.getpwnam('am114mon').pw_uid
    policy = json.loads(Path('/opt/am114-policy/config.json').read_text())
    db = Path(os.environ['AM114_JOBS']) / 'scheduler.sqlite3'
    store = SchedulerStore(db, attach_existing=not trial or db.exists(), **scheduler_options_114(policy, pool=True))
    PoolGuard(store, direct_capacity)
    LOG.info('API concurrency %s', store.dynamic.settings())
    runtime = Path(os.environ['RUNTIME_DIRECTORY'])
    sock = socket.socket(socket.AF_UNIX)
    sock.bind(str(runtime/'queue.sock'))
    for path, mode in ((runtime, '--x'), (runtime/'queue.sock', 'rw-')):
        subprocess.run(['/usr/bin/setfacl', '-m', f'u:{gateway_uid}:{mode}', str(path)], check=True)
    web.run_app(application(store, endpoints, gateway_uid), sock=sock, access_log=None)
