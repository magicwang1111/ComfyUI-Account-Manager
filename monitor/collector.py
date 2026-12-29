"""Read-only process and host observation, independent of ComfyUI imports."""

import copy
import hashlib
import json
import re
import sqlite3
import os
import time
from pathlib import Path

import psutil

from .storage_rates import StorageRates, pressure
from .connection_storage import live_pulse, worker_evidence


def ingress_snapshot(scheduler, instance, now, directory=Path('/dev/shm')):
    """Read the existing bounded per-process sample without touching the lease DB."""
    if not scheduler or not hasattr(os,'geteuid') or instance.get('connection')!='online':
        return None
    try:
        path = Path(scheduler).parent / 'port_leases.sqlite3'
        key = hashlib.sha256(os.fsencode(path.resolve())).hexdigest()[:24]
        folder = directory / f'am-pressure-{os.geteuid()}-{key}'
        sample = folder / f"health-{int(instance['port'])}.json"
        if folder.is_symlink() or folder.stat().st_uid != os.geteuid() or sample.is_symlink() or sample.stat().st_size > 262144:
            return None
        row = json.loads(sample.read_bytes())
        if (row['pid'] != instance['pid'] or row['port'] != instance['port'] or not 0 <= now-row['at'] < 12):
            return None
        sources = row['sources']
        return dict(at=row['at'], counts={k:int(sources['counts'].get(k,0)) for k in ('web','api','unknown')},
                    recent=[[int(t),str(uid),str(channel),str(kind)] for t,uid,channel,kind in sources['recent'][:12]])
    except (OSError, KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return None


def recovery_status(root, port, now):
    if not root:
        return None
    try:
        path = Path(root) / f"recovery-{port}.json"
        if path.stat().st_size > 2048:
            return None
        event = json.loads(path.read_text(encoding="utf-8"))
        phase, reason = event["phase"], event["reason"]
        if (event["port"] == port and 0 <= now - event["at"] <= 420
                and phase in ("confirming", "blocked", "would_restart", "stopping",
                              "starting_replacement", "probing", "verified")
                and re.fullmatch("[a-zA-Z_]{0,64}", reason)):
            return {"phase": phase, "reason": reason, "at": event["at"]}
    except (ValueError, TypeError, KeyError, OSError):
        pass
    return None


class Collector:
    def __init__(self, source, config, *, clock=time.time, system=psutil):
        self.source = source
        self.config = config
        self.clock = clock
        self.system = system
        self.last_success_at = None
        self.last_host_success_at = None
        self._processes = {}
        self._observations = {}
        self._last_at = None
        self._conditions = {}
        self.storage_rates = StorageRates()
        self._host_primed = False

    def _host(self):
        host = {}
        try:
            cpu = self.system.cpu_percent(interval=None)
            host['cpu_percent'] = cpu if self._host_primed else None
            self._host_primed = True
            memory = self.system.virtual_memory()
            swap = self.system.swap_memory()
            host.update(memory_total=memory.total, memory_used=memory.total - memory.available,
                        memory_available=memory.available, memory_percent=memory.percent,
                        swap_total=swap.total, swap_used=swap.used, swap_percent=swap.percent)
        except (OSError, psutil.Error):
            host['error_code'] = 'HOST_SAMPLE_FAILED'
        disks, seen = [], set()
        for path in self.config.disk_paths:
            try:
                path = Path(path).resolve()
                device = os.stat(path).st_dev
                if device in seen:
                    continue
                seen.add(device)
                usage = self.system.disk_usage(str(path))
                disks.append(dict(path=str(path), total=usage.total, used=usage.used,
                                  free=usage.free, percent=usage.percent))
            except (OSError, psutil.Error):
                disks.append(dict(path=str(path), total=None, used=None, free=None,
                                  percent=None, error_code='DISK_SAMPLE_FAILED'))
        host['disks'] = disks
        return host

    @staticmethod
    def _command_identity(process, port):
        args = process.cmdline()
        named_port = any(arg == '--port=' + str(port) for arg in args)
        for index, arg in enumerate(args[:-1]):
            if arg == '--port' and args[index + 1] == str(port):
                named_port = True
        main = any(Path(arg).name.lower() == 'main.py' for arg in args)
        comfy = any('comfyui' in arg.lower() for arg in args)
        if main and not comfy:
            comfy = 'comfyui' in process.cwd().lower()
        return bool(named_port and main and comfy)

    def _process(self, worker):
        port, pid = int(worker['port']), int(worker['pid'])
        data = dict(process_state='unknown', cpu_percent=None, rss_bytes=None,
                    process_created_at=None, identity_verified=False)
        try:
            # Construct afresh to detect PID reuse; reuse only the verified object
            # for psutil's CPU delta baseline.
            fresh = self.system.Process(pid)
            created = fresh.create_time()
            data['process_created_at'] = created
            previous = self._processes.get(port)
            changed = previous is not None and previous[:2] != (pid, created)
            if not self._command_identity(fresh, port) or created > worker['last_heartbeat'] + 1:
                self._processes.pop(port, None)
                data['process_state'] = 'identity_mismatch'
                return data
            process = previous[2] if previous and not changed else fresh
            data.update(process_state='ok', identity_verified=True,
                        rss_bytes=process.memory_info().rss)
            value = process.cpu_percent(interval=None)
            if previous and not changed:
                data['cpu_percent'] = value
            self._processes[port] = (pid, created, process)
            data['process_restarted'] = changed
        except psutil.NoSuchProcess:
            self._processes.pop(port, None)
            data['process_state'] = 'exited'
        except (psutil.AccessDenied, PermissionError):
            self._processes.pop(port, None)
            data['process_state'] = 'access_denied'
        except (psutil.Error, OSError, ValueError, TypeError):
            self._processes.pop(port, None)
            data['process_state'] = 'sample_failed'
        return data

    def _age(self, key, now, continuous):
        previous = self._observations.get(key)
        since = previous[0] if previous and continuous and previous[1] == self._last_at else now
        self._observations[key] = (since, now)
        return max(0.0, now - since)

    def _alert(self, alerts, key, active, message, **details):
        count = self._conditions.get(key, 0) + 1 if active else 0
        self._conditions[key] = count
        if count >= 2:
            alerts.append(dict(code=key, message=message, **details))

    def sample(self):
        now = self.clock()
        interval = float(self.config.interval)
        continuous = self._last_at is not None and 0 < now - self._last_at <= interval * 1.5
        host = self._host()
        if not host.get('error_code'):
            self.last_host_success_at = now
        alerts = []
        try:
            source = self.source.snapshot()
            self.last_success_at = now
            source_error = None
        except Exception:
            # No exception text is exposed: sqlite errors may contain paths.
            source = dict(workers=[], jobs=[], counts=None, draining=None)
            source_error = 'SOURCE_UNAVAILABLE'
            alerts.append(dict(code=source_error, message='调度数据采集失败，实例和队列状态未知'))
        if getattr(self.config, 'database', None):
            from .canvas_tracking import include_canvas
            try:
                include_canvas(source, self.config.database)
            except (OSError, sqlite3.Error):
                source['partial'] = True
                alerts.append(dict(code='CANVAS_INDEX', message='独立画布任务索引暂时不可用'))
        workers = {int(row['port']): row for row in source.get('workers', [])}
        jobs = {row['prompt_id']: copy.copy(row) for row in source.get('jobs', [])}
        running = {}
        for row in jobs.values():
            if row.get('status') == 'running':
                running.setdefault(row.get('worker_port'), []).append(row)
        instances = []
        draining = source.get('draining')
        for port in self.config.ports:
            row = dict(port=port, pid=None, connection='unknown', work_state='unknown',
                       draining=None if draining is None else port in draining,
                       cpu_percent=None, rss_bytes=None, heartbeat_age=None,
                       prompt_id=None, owner_id=None, observed_seconds=None,
                       anomaly=None, identity_verified=False)
            worker = workers.get(port)
            if source_error:
                row['anomaly'] = '调度数据不可用'
            elif worker is None:
                row.update(connection='unregistered', anomaly='实例未注册')
            else:
                row.update(pid=worker['pid'], heartbeat_age=max(0, now - worker['last_heartbeat']))
                process = self._process(worker)
                row.update(process)
                if process['process_state'] == 'exited':
                    row.update(connection='process_exited', anomaly='进程已退出')
                elif process['process_state'] == 'identity_mismatch':
                    row.update(connection='unknown', anomaly='PID 或进程身份不符，停止归属')
                elif row['heartbeat_age'] > self.config.heartbeat_timeout:
                    row.update(connection='heartbeat_timeout', anomaly='实例心跳超时')
                else:
                    row['connection'] = 'online'
                    active = worker.get('active_prompt_id')
                    matches = running.get(port, [])
                    if process['process_state'] != 'ok':
                        row['anomaly'] = '进程指标不可读取，忙闲待核对'
                    elif not active and not matches and not source.get('partial'):
                        row['work_state'] = 'idle'
                    elif len(matches) == 1 and matches[0]['prompt_id'] == active:
                        job = matches[0]
                        key = ('worker', port, worker['pid'], process['process_created_at'],
                               active, job.get('wait_round', 0))
                        row.update(work_state='busy', prompt_id=active, owner_id=job['owner_id'],
                                   observed_seconds=self._age(key, now, continuous))
                    else:
                        row['anomaly'] = '运行任务与实例指针不一致，忙闲待核对'
            root = getattr(self.config, "connection_dir", None)
            if root is None and getattr(self.config, "scheduler", None):
                root = Path(self.config.scheduler).parent / "resource-monitor"
            thread = "unknown"
            if root and worker and row["identity_verified"]:
                thread, _ = worker_evidence(Path(root) / f"worker-{port}.json", port, worker["pid"], now)
                if row['connection'] == 'heartbeat_timeout' and live_pulse(Path(root), worker, now):
                    row.update(connection='online', work_state='unknown', anomaly='独立心跳正常，调度库写入延迟')
                    alerts.append(dict(code='DATABASE_BUSY_' + str(port), port=port, message=row['anomaly']))
            isolated = bool(worker and worker.get("quarantine_reason"))
            row.update(worker_thread=thread, quarantined=isolated if worker else None,
                       recovery=recovery_status(root, port, now))
            if isolated or thread in ("dead", "identity_conflict", "blocked", "startup_timeout"):
                message = "故障隔离中" if isolated else "执行线程异常，请核对"
                if row["connection"] == "online":
                    if row["work_state"] == "idle":
                        row["work_state"] = "unknown"
                    row["anomaly"] = ("在线但不可接单" if isolated else "在线但接单状态异常") + " · " + message
                alerts.append(dict(code="WORKER_" + str(port), port=port, message=message))
            # Maintenance suppresses only expected offline notices, never resource
            # warnings or genuine identity conflicts.
            offline = row['connection'] in ('unregistered', 'process_exited', 'heartbeat_timeout')
            self._alert(alerts, 'INSTANCE_' + str(port), offline and not row['draining'],
                        row['anomaly'] or '实例异常', port=port)
            self._alert(alerts, 'PROCESS_' + str(port),
                        row.get('process_state') in ('identity_mismatch', 'sample_failed', 'access_denied'),
                        row['anomaly'] or '进程采集异常', port=port)
            instances.append(row)
        active_jobs = []
        for job in jobs.values():
            # The source is already sanitised. Project explicitly to avoid
            # accidental disclosure if its implementation gains extra fields.
            item = {key: job.get(key) for key in ('prompt_id', 'owner_id', 'status', 'ingress_port', 'request_source', 'retry_source',
                    'worker_port', 'submitted_at', 'started_at', 'wait_round', 'summary', 'reason_code')}
            item['disk_wait'] = bool(job.get('disk_wait'))
            if job.get('disk_wait'):
                item.update(summary='等待磁盘空间（调度器标记）', reason_code='disk_wait')
            elif item['status'] == 'waiting' and not item['summary']:
                item['summary'] = '等待恢复'
            key = ('job', item['prompt_id'], item['status'], item['worker_port'], item['wait_round'])
            age = self._age(key, now, continuous and not source_error)
            if item['status'] == 'queued' and item['started_at'] is None:
                age = max(0, now - item['submitted_at']) if item['submitted_at'] is not None else None
                item['duration_basis'] = 'submitted'
            else:
                item['duration_basis'] = 'observed_lower_bound'
            item['observed_seconds'] = age
            active_jobs.append(item)
            self._alert(alerts, 'LONG_QUEUE_' + item['prompt_id'],
                        item['status'] == 'queued' and age is not None and age > self.config.queue_warn_seconds,
                        '任务排队时间超过阈值', prompt_id=item['prompt_id'], owner_id=item['owner_id'])
            self._alert(alerts, 'LONG_RUNNING_' + item['prompt_id'],
                        item['status'] == 'running' and age is not None and age > self.config.running_warn_seconds,
                        '任务连续观测执行时间超过阈值', prompt_id=item['prompt_id'], owner_id=item['owner_id'])
        if not self.config.demo and self.system is psutil and Path('/proc/pressure/io').exists():
            host['io_pressure'] = pressure()
            self._alert(alerts, 'IO_PRESSURE', host['io_pressure'].get('some', [0])[0] > 30,
                        '磁盘 I/O 等待压力超过 30%，请查看读写排行')
            try:
                host['io_processes'] = self.storage_rates.sample(now, instances, interval)
            except (psutil.Error, OSError, AttributeError, NotImplementedError):
                host['io_processes'] = None
        total, available = host.get('memory_total'), host.get('memory_available')
        self._alert(alerts, 'LOW_MEMORY', bool(total and available is not None and
                    available / total * 100 < self.config.memory_warn_percent), '服务器可用内存不足')
        for index, disk in enumerate(host['disks']):
            self._alert(alerts, 'LOW_DISK_' + str(index), disk['free'] is not None and
                        disk['free'] < self.config.disk_warn_gb * 1024 ** 3, '监测磁盘剩余空间不足', disk_index=index)
            if disk.get('error_code'):
                alerts.append(dict(code='DISK_SAMPLE_FAILED', message='磁盘数据采集失败', disk_index=index))
        if host.get('error_code'):
            alerts.append(dict(code='HOST_SAMPLE_FAILED', message='主机资源采集失败'))
        if source.get('partial'):
            alerts.append(dict(code='ACTIVE_LIST_PARTIAL', message='活动任务超过展示上限，实例空闲状态待核对'))
        if draining is None and not source_error:
            alerts.append(dict(code='DRAINING_UNKNOWN', message='排空标记读取失败'))
        self._observations = {key: value for key, value in self._observations.items() if value[1] == now}
        # Limit warning state to current conditions, avoiding memory growth with
        # every task ever observed.
        current_ids = set(jobs)
        self._conditions = {key: value for key, value in self._conditions.items()
                            if not key.startswith(('LONG_QUEUE_', 'LONG_RUNNING_')) or
                            key.removeprefix('LONG_QUEUE_').removeprefix('LONG_RUNNING_') in current_ids}
        self._last_at = now
        counts = dict(online=0, idle=0, busy=0, offline=0, unknown=0, draining=0)
        for row in instances:
            if not self.config.demo:
                row['ingress'] = ingress_snapshot(getattr(self.config,'scheduler',None), row, now)
            if row['connection'] == 'online':
                counts['online'] += 1
            elif row['connection'] == 'unknown':
                counts['unknown'] += 1
            else:
                counts['offline'] += 1
            if row['work_state'] in ('idle', 'busy'):
                counts[row['work_state']] += 1
            counts['draining'] += int(row['draining'] is True)
        return dict(at=now, last_success_at=self.last_success_at,
                    host_last_success_at=self.last_host_success_at, host=host,
                    instances=instances, instance_counts=counts, counts=source.get('counts'),
                    active_jobs=active_jobs, alerts=alerts,
                    partial=bool(source_error or source.get('partial') or draining is None or host.get('error_code') or
                                 any(d.get('error_code') for d in host['disks'])),
                    error_code=source_error, demo=bool(self.config.demo))
