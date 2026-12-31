"""Observe authenticated uploads once at the employee gateway. No media is retained."""
import asyncio
from collections import defaultdict, deque
import json
import logging
import re
import sqlite3
import time

from aiohttp import web

from .connection_storage import atomic_json
from .upload_metrics import Upload, UploadStore

LOG = logging.getLogger(__name__)


class Transfer(Upload):
    async def stream(self, source):
        async for block in source:
            self.body(len(block))
            if self.body_bytes == self.row['expected_body_bytes']:
                self.body_done = self.last
            yield block

    def accepted(self, length, data):
        # One file per successful media request. Older workers do not report length.
        self.file_coverage = True
        self.file_count = self.files_complete = 1
        name = data.get('name') if isinstance(data, dict) else None
        ext = name.rpartition('.')[2].lower() if isinstance(name, str) else ''
        if re.fullmatch('[a-z0-9]{1,12}', ext):
            self.files = [{'extension': '.' + ext}]
        if (not length or not re.fullmatch('[0-9]{1,10}', length)
                or not 0 < int(length) <= self.body_bytes or self.body_done is None):
            self.encoded_file = True  # Unknown; never count multipart framing as file bytes.
            return
        self.file_bytes = int(length)
        self.file_first, self.file_last = self.start, self.body_done

    def snapshot(self):
        row = super().snapshot()
        if row['stage'] == 'failed' and not row['error']:
            row['error'] = 'upload_rejected'
        row['observation'] = 'gateway_body_interval'
        # Only the body interval is known, not the first/last multipart file byte.
        row.update(first_file_at=None, file_completed_at=None, file_rate_5s=None)
        return row


class GatewayUploads:
    def __init__(self, root):
        self.root = root
        self.config = None
        self.active = set()
        self.pending = defaultdict(lambda: deque(maxlen=256))
        self.stores = {}
        self.failures = self.dropped = 0
        self.maintenance = 0
        self.stop = asyncio.Event()

    async def observe(self, request, uid, username, slot, send):
        if not self.config or not self.config['upload_monitor_enabled']:
            return await send()
        if len(self.active) >= 256:
            self.dropped += 1
            return await send()
        port = 8179 + slot
        upload = Transfer(request, port, self.config)
        upload.row.update(authenticated_user_id=uid, authenticated_username=username, request_source='api' if request.get('employee_identity') else 'web')
        upload.row.pop('source_ip', None)
        self.active.add(upload)
        request['gateway_upload'] = upload
        try:
            response = await send()
            upload.status = response.status
            return response
        except web.HTTPException as exc:
            upload.status = exc.status
            raise
        except asyncio.CancelledError:
            upload.error = 'cancelled'
            raise
        except Exception:
            upload.error = 'handler_failed'
            raise
        finally:
            self.active.discard(upload)
            upload.ended = upload.clock()
            try:
                upload.sample()
                queue = self.pending[port]
                if len(queue) == queue.maxlen:
                    self.dropped += 1
                queue.append(upload.snapshot())
            except Exception:
                self.failures += 1
                LOG.warning('Upload measurement unavailable')

    def settings(self):
        data = json.loads((self.root/'settings.json').read_bytes())
        for key in ('monitor_enabled','keep_curves','alerts_enabled'):
            if type(data['upload_'+key]) is not bool:
                raise ValueError('upload configuration')
        for key in ('min_bytes','slow_bytes_per_second','slow_seconds','stall_seconds','retention_days'):
            value = data['upload_'+key]
            if type(value) is not int or value <= 0:
                raise ValueError('upload threshold')
        return data

    async def tick(self):
        try:
            self.config = await asyncio.to_thread(self.settings)
        except (OSError, ValueError, KeyError, TypeError):
            self.failures += 1
        active = defaultdict(list)
        for upload in self.active:
            upload.sample()
            active[upload.row['instance_port']].append(upload.snapshot())
        ports = set(active) | set(self.pending)
        if self.config and time.monotonic() >= self.maintenance:
            known = await asyncio.to_thread(lambda: list(self.root.glob('uploads-*.sqlite3')))
            ports.update(p for p in range(8180,8188) if self.root/f'uploads-{p}.sqlite3' in known)
            self.maintenance = time.monotonic() + 3600
        for port in ports:
            batch = self.pending.pop(port, deque(maxlen=256))
            if port not in self.stores:
                self.stores[port] = UploadStore(self.root, port)
            try:
                await asyncio.to_thread(self.stores[port].persist, active[port], list(batch), self.config)
            except (OSError, ValueError, sqlite3.Error):
                self.failures += 1
                newer = self.pending.pop(port, ())
                self.dropped += max(0, len(newer)+len(batch)-batch.maxlen)
                batch.extend(newer)
                self.pending[port] = batch
        await asyncio.to_thread(atomic_json, self.root/'health.json', dict(
            at=time.time(), enabled=self.config and self.config['upload_monitor_enabled'],
            failures=self.failures, dropped=self.dropped))

    async def run(self):
        while not self.stop.is_set():
            try:
                await self.tick()
            except Exception:
                self.failures += 1
                LOG.warning('Gateway upload telemetry unavailable')
            if self.stop.is_set():
                return
            try:
                await asyncio.wait_for(self.stop.wait(), 2)
            except asyncio.TimeoutError:
                pass

    async def close(self):
        for store in self.stores.values():
            await asyncio.to_thread(store.close)

    async def lifecycle(self, app):
        task = asyncio.create_task(self.run())
        try:
            yield
        finally:
            self.stop.set()
            await task
            try:
                if self.pending:
                    await self.tick()
            except (OSError, sqlite3.Error):
                LOG.warning('Final upload flush unavailable')
            finally:
                await self.close()
