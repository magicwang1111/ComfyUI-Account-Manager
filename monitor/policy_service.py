"""Worker-side policy and telemetry. Run only with a systemd-owned Unix socket."""
import asyncio
import json
import logging
import time
from contextlib import closing, suppress
import os
from pathlib import Path
import socket
import sqlite3
import struct

from aiohttp import web
from .connection_storage import MonitorStorage
from .upload_storage import read_uploads


class Directory:
    """A per-request projection with no account credentials or mutation methods."""
    def __init__(self, roles):
        self.rows = {uid: dict(username='', admin=admin) for uid, admin in roles.items()}

    def load_users(self):
        return self.rows

    def get_user(self, *, user_id):
        return (user_id, self.rows[user_id]) if user_id in self.rows else (None, {})

    def admin(self, uid):
        return self.rows.get(uid, {}).get('admin', False)


class PoolResources:
    """Isolated workers have no legacy HTTP plugin. Only publish verified process data."""
    def __init__(self, jobs):
        self.jobs = jobs
        self.processes = {}
        self.snapshots = {}
        self.saved = {}

    def current(self):
        now = time.time()
        snapshots = self.snapshots
        return [dict(row, stale=not 0 <= now-row.get('at', 0) < 15)
                for port in range(8180, 8188)
                for row in [snapshots.get(port, dict(instance_port=port, pool=True))]]

    def sample(self):
        import psutil
        with closing(sqlite3.connect((self.jobs/'scheduler.sqlite3').as_uri()+'?mode=ro',
                                    uri=True, timeout=1)) as db:
            rows = db.execute('SELECT port,pid,last_heartbeat,worker_epoch,registered_at,active_prompt_id IS NOT NULL '
                              'FROM scheduler_workers WHERE port BETWEEN 8180 AND 8187').fetchall()
        now = time.time()
        snapshots = {}
        for port, pid, beat, epoch, registered, busy in rows:
            if not epoch or not registered or not beat or not 0 <= now-beat < 15:
                continue
            try:
                proc = psutil.Process(pid)
                args = proc.cmdline()
                started = proc.create_time()
                named_port = any(a == '--port' and b == str(port) for a, b in zip(args, args[1:]))
                if '/ComfyUI/main.py' not in args or not named_port or started > registered+1:
                    continue
                previous = self.processes.get(port)
                primed = previous is not None and previous == proc
                if primed:
                    proc = previous
                cpu = proc.cpu_percent()
                self.processes[port] = proc
                resource = dict(started_at=started, uptime_seconds=now-started,
                                cpu_percent=cpu if primed else None, rss_bytes=proc.memory_info().rss)
                # Linux 6.2+ exposes the count without access to descriptor targets.
                with suppress(OSError, ValueError, IndexError):
                    count = Path(f'/proc/{pid}/fd').stat().st_size
                    soft = int(Path(f'/proc/{pid}/limits').read_text().split('Max open files')[1].split()[0])
                    if count > 0 and soft > 0:
                        resource.update(fd_total=count, fd_soft=soft, fd_ratio=count/soft)
                if not proc.is_running():
                    continue
                snapshot = dict(at=now, instance_port=port, pid=pid, lifecycle=epoch, sample_interval=5,
                                pool=True, heartbeat=beat, busy=bool(busy), resource=resource,
                                resource_summary=resource, counts={}, alerts=[])
                snapshots[port] = snapshot
            except (psutil.Error, OSError, sqlite3.Error):
                logging.exception('Worker resource sample failed on port %d', port)

        self.snapshots = snapshots
        self.processes = {p: self.processes[p] for p in snapshots}
        # Keep five-second readings in memory. Write at most one primed sample per minute.
        for port, snapshot in snapshots.items():
            minute = int(now // 60)
            if self.saved.get(port) == minute or snapshot['resource']['cpu_percent'] is None:
                continue
            try:
                MonitorStorage(self.jobs/'resource-monitor', port).write(snapshot, [])
                self.saved[port] = minute
            except (OSError, sqlite3.Error):
                logging.exception('Worker history write failed on port %d', port)

    async def lifecycle(self, app):
        async def collect():
            while True:
                try:
                    await asyncio.to_thread(self.sample)
                except Exception:
                    logging.exception('Pool resource sampling failed')
                await asyncio.sleep(5)
        task = asyncio.create_task(collect())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


def application(root, config, monitor_uid):
    # Deployed as a namespace containing only the required pure Python modules.
    from am_runtime.utils.port_leases import PortLeases, DEFAULTS
    from am_runtime.utils.port_policy import PortPolicy
    from am_runtime.utils.scheduler_store import SchedulerStore, scheduler_options_114
    from am_runtime.utils.direct_gate import ResourceGate, SharedSampler

    jobs = root/'jobs'
    leases = PortLeases(root/'leases.sqlite3', {k: config[k] for k in DEFAULTS if k in config})
    leases.overview()
    pool = os.getenv('AM114_POOL') == '1'
    queue = SchedulerStore(jobs/'scheduler.sqlite3', attach_existing=True, **scheduler_options_114(config, pool=pool))
    storage = MonitorStorage(jobs/'resource-monitor', 0)

    def gate_snapshot():
        gate = ResourceGate(leases, queue, root)
        gate.employee_pool = pool
        gate.monitor_dir = storage.root
        sampler = SharedSampler(gate)
        gate.folder = sampler.folder
        try:
            sample = json.loads(sampler.snapshot.read_bytes())
            if 0 <= gate.clock()-sample['metrics']['at'] < sample['config']['sample_ttl']:
                gate.metrics, gate.report = sample['metrics'], sample.get('report', {})
                gate.config, gate.sampler_pid = sample['config'], sample['pid']
                gate.io_blocked, gate.blocked = sample['io'], sample['blocked']
        except (KeyError, ValueError, OSError, TypeError):
            pass
        return gate

    async def handle(request):
        sock = request.transport.get_extra_info('socket')
        _, uid, _ = struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != monitor_uid:
            raise web.HTTPForbidden()
        data = await request.json()
        kind = request.match_info['kind']
        if kind == 'employee_policy' and pool:
            def access():
                with leases.connect() as db:
                    c = sampler_gate.settings(db)
                    accounts = {owner:json.loads(raw) for owner,raw in db.execute(
                        "SELECT owner,value FROM direct_settings WHERE owner<>''")}
                    return dict(enabled=c['enabled'],prompt=c['prompt_enabled'],accounts=accounts)
            return web.json_response(await asyncio.to_thread(access))
        if kind == 'upload_config' and pool:
            settings = await asyncio.to_thread(leases.config)
            return web.json_response({k:v for k,v in settings.items() if k.startswith('upload_')})
        if kind == 'uploads':
            source = jobs/'upload-monitor'
            if not source.is_dir():
                raise web.HTTPServiceUnavailable()
            return web.json_response(await asyncio.to_thread(read_uploads, source, **data))
        if kind == 'connections':
            if pool:
                return web.json_response(dict(pool=True, instances=resources.current()))
            return web.json_response(dict(instances=await asyncio.to_thread(storage.current)))
        if kind == 'history':
            return web.json_response(dict(samples=await asyncio.to_thread(storage.history, **data),
                                          maintenance=await asyncio.to_thread(storage.maintenance, **data)))
        if kind != 'policy':
            raise web.HTTPNotFound()
        directory = Directory(data['roles'])
        actor, action = data['actor'], data['change']
        if not directory.admin(actor) or action.get('action') not in (
                'read','quota','release','concurrency','cleanup','direct','configure','remove_limits'):
            raise web.HTTPForbidden()
        policy = PortPolicy(leases, 0, directory, directory.admin, queue)
        policy.resource_gate = await asyncio.to_thread(gate_snapshot)
        if action['action'] == 'remove_limits':
            owner = action['user_id']
            if owner in directory.rows:
                raise web.HTTPBadRequest()
            def remove():
                queue.set_user_limit(owner, None)
                with leases.connect(True) as db:
                    for table in ('leases', 'quotas'):
                        db.execute(f'DELETE FROM {table} WHERE user_id=?',(owner,))
                    leases.event(db, actor, owner, None, 'delete_user')
            await asyncio.to_thread(remove)
            action = {'action':'read'}
        return await policy.admin_result(actor, action)

    app = web.Application(client_max_size=1024*1024)
    if pool:
        # Pool workers do not run the plugin's shared sampler. Use its existing leader lock.
        from . import pool_admission
        from am_runtime.utils.direct_gate import ERRORS, pressure
        sampler_gate = ResourceGate(leases, queue, root)
        sampler_gate.employee_pool = True
        sampler_gate.port = 443
        sampler_gate.monitor_dir = storage.root
        resources = PoolResources(jobs)
        app.cleanup_ctx.extend([sampler_gate.lifecycle, resources.lifecycle,
                                pool_admission.lifecycle(sampler_gate,monitor_uid,ERRORS,pressure)])
    app.router.add_post('/{kind}', handle)
    return app


if __name__ == '__main__':
    import pwd
    if os.environ.get('LISTEN_PID') != str(os.getpid()) or os.environ.get('LISTEN_FDS') != '1':
        raise SystemExit('Expected a single socket from systemd')
    listener = socket.socket(fileno=3)
    if listener.family != socket.AF_UNIX:
        raise SystemExit('Unix socket required')
    config = json.loads(Path('/opt/am114-policy/config.json').read_text())
    web.run_app(application(Path('/var/lib/am-lab'), config, pwd.getpwnam('am114mon').pw_uid),
                sock=listener, access_log=None)
