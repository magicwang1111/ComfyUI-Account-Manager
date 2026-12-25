"""Private snapshots of encoded model inputs. Independent of input/ and result uploads."""
import asyncio
import hashlib
import io
import json
import logging
import mimetypes
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from pathlib import Path

from aiohttp import web

LOG = logging.getLogger(__name__)


def media_extension(head):
    for signature, ext in ((b'\xff\xd8\xff', 'jpg'), (b'\x89PNG\r\n\x1a\n', 'png'),
                           (b'GIF87a', 'gif'), (b'GIF89a', 'gif'), (b'\x1aE\xdf\xa3', 'webm')):
        if head.startswith(signature):
            return ext
    if head.startswith(b'RIFF') and head[8:12] == b'WEBP':
        return 'webp'
    if head[4:8] == b'ftyp' and head[8:11] not in (b'M4A', b'M4B'):
        return 'mp4'
    if head.startswith(b'RIFF') and head[8:12] == b'WAVE':
        return 'wav'
    if head.startswith(b'RIFF') and head[8:12] == b'AVI ':
        return 'avi'
    if head.startswith(b'fLaC'):
        return 'flac'
    if head.startswith(b'OggS'):
        return 'ogg'
    if head.startswith(b'ID3') or (len(head) > 1 and head[0] == 255 and head[1] & 224 == 224):
        return 'mp3'
    if head[4:8] == b'ftyp':
        return 'm4a'
    if head.startswith(b'BM'):
        return 'bmp'
    raise ValueError('unsupported reference type')


def input_path(root, value):
    if not isinstance(value, str) or not value or '\x00' in value:
        return None
    value = value.removesuffix('[input]').rstrip()
    path = Path(value)
    if path.is_absolute() or '..' in path.parts:
        return None
    root = Path(root).resolve()
    path = (root / path).resolve()
    if path.is_relative_to(root) and path.is_file():
        return path


def input_middleware(archive, get_directory):
    @web.middleware
    async def capture(request, handler):
        response = await handler(request)
        path = '/prompt' if request.get('am_prompt_checked') else request.path.removeprefix('/api')
        if (request.method != 'POST' or not request.get('user_id') or response.status not in (200, 201)
                or path not in ('/upload/image', '/upload/mask', '/assets', '/prompt')):
            return response
        try:
            body = json.loads(response.body)
            root = get_directory()
            if path == '/prompt':
                graph = (await request.json())['prompt']
                await asyncio.to_thread(archive.capture_graph, root, body['prompt_id'], graph)
            elif path == '/assets':
                from app.assets.api.routes import resolve_asset_for_download
                asset = await asyncio.to_thread(resolve_asset_for_download, reference_id=body['id'], record_access=False)
                await asyncio.to_thread(archive.ingest, Path(asset.abs_path))
            elif body.get('type') == 'input':
                file = input_path(root, os.path.join(body.get('subfolder') or '', body['name']))
                if file:
                    await asyncio.to_thread(archive.ingest, file)
        except Exception as exc:
            # Never turn an accepted task into a client retry / duplicate generation.
            LOG.error('Input archive failed endpoint=%s error=%s', path, type(exc).__name__)
        return response
    return capture


class ReferenceArchive:
    def __init__(self, root, reserve_bytes=32 * 1024**3):
        self.root = Path(root)
        self.reserve = reserve_bytes
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.downloads = ThreadPoolExecutor(max_workers=2, thread_name_prefix='reference-fetch')
        self.database = self.root / 'references.sqlite3'
        with closing(sqlite3.connect(self.database, timeout=15)) as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS objects(name TEXT PRIMARY KEY, ready INTEGER DEFAULT 0,
                    lease TEXT, due REAL DEFAULT 0, attempts INTEGER DEFAULT 0);
                CREATE INDEX IF NOT EXISTS pending ON objects(ready,due);
                CREATE TABLE IF NOT EXISTS refs(
                    id INTEGER PRIMARY KEY, prompt TEXT NOT NULL, node TEXT NOT NULL,
                    item INTEGER NOT NULL, name TEXT NOT NULL, size INTEGER NOT NULL,
                    created TEXT DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(prompt,node,item,name));
            ''')

    def _remote(self, context, url):
        from .cloud_archive import download_remote
        try:
            if shutil.disk_usage(self.root).free < self.reserve + 512 * 1024**2:
                raise OSError('insufficient space for remote media')
            with tempfile.TemporaryDirectory(dir=self.root) as tmp:
                dest = str(Path(tmp) / 'media')
                download_remote(url, dest, 512 * 1024**2)
                self.save(context, dest)
        except Exception as exc:
            LOG.warning('Remote reference unavailable prompt=%s node=%s error=%s',
                        context.prompt_id, context.node_id, type(exc).__name__)

    def save(self, context, source):
        if context is None:
            return
        try:
            if isinstance(source, str) and source.startswith(('https://','http://')):
                self.downloads.submit(self._remote, context, source)
                return
            self.ingest(source, context)
        except Exception as exc:
            LOG.error('Reference archive failed prompt=%s node=%s error=%s',
                      context.prompt_id, context.node_id, type(exc).__name__)

    def capture_graph(self, root, prompt, graph):
        for node, spec in graph.items():
            for field, value in spec.get('inputs', {}).items():
                if not isinstance(value, str) or len(value) > 2048:
                    continue
                media_field = field.lower().startswith(('image', 'video', 'audio', 'file', 'mask',
                    'local_', 'reference_', 'path', 'first_frame', 'last_frame', 'asset_', 'sound'))
                if not media_field and not (mimetypes.guess_type(value.split('?')[0])[0] or '').startswith(
                        ('image/', 'video/', 'audio/')):
                    continue
                context = SimpleNamespace(prompt_id=prompt, node_id=str(node), list_index=0)
                if value.startswith(('https://', 'http://')):
                    self.save(context, value)
                    continue
                try:
                    file = input_path(root, value)
                    if file:
                        self.ingest(file, context)
                except Exception as exc:
                    LOG.error('Input archive failed prompt=%s node=%s error=%s', prompt, node, type(exc).__name__)

    def ingest(self, source, context=None):
        with (io.BytesIO(source) if isinstance(source, (bytes, bytearray)) else open(source, 'rb')) as stream:
            name, size = self._store(stream, getattr(source, 'suffix', ''))
        with closing(sqlite3.connect(self.database, timeout=15)) as db, db:
            db.execute('INSERT OR IGNORE INTO objects(name) VALUES(?)', (name,))
            if context is not None:
                db.execute('INSERT OR IGNORE INTO refs(prompt,node,item,name,size) VALUES(?,?,?,?,?)',
                           (context.prompt_id, str(context.node_id), context.list_index or 0, name, size))

    def _store(self, stream, suffix=''):
        try:
            ext = media_extension(stream.read(16))
        except ValueError:
            if not suffix:
                raise
            ext = suffix[1:].lower() if suffix[1:].isascii() and suffix[1:].isalnum() and len(suffix) <= 12 else 'bin'
        size = stream.seek(0, os.SEEK_END)
        stream.seek(0)
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
        name = digest.hexdigest() + '.' + ext
        with closing(sqlite3.connect(self.database, timeout=15)) as db:
            if db.execute('SELECT 1 FROM objects WHERE name=? AND ready=1', (name,)).fetchone():
                return name, size
        directory = self.root / name[:2]
        directory.mkdir(mode=0o700, exist_ok=True)
        dest = directory / name
        try:
            if dest.stat().st_size == size:
                return name, size
        except FileNotFoundError:
            pass
        if shutil.disk_usage(directory).free < self.reserve + size:
            raise OSError('reference archive disk reserve reached')
        stream.seek(0)
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as out:
            tmp = Path(out.name)
            try:
                copied = hashlib.sha256()
                for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                    out.write(chunk)
                    copied.update(chunk)
                if copied.digest() != digest.digest() or out.tell() != size:
                    raise OSError('input changed while archiving')
                out.flush()
                os.fsync(out.fileno())
                out.close()
                os.replace(tmp, dest)
            finally:
                out.close()
                tmp.unlink(missing_ok=True)
        with closing(sqlite3.connect(self.database, timeout=15)) as db:
            if db.execute('SELECT 1 FROM objects WHERE name=? AND ready=1', (name,)).fetchone():
                dest.unlink(missing_ok=True)
        return name, size


class ReferenceUploader:
    def __init__(self, archive, cloud):
        self.archive = archive
        self.cloud = cloud
        self.stop = threading.Event()

    def key(self, name):
        cfg = self.cloud.config
        return f'{cfg.prefix}/private/references/{cfg.server_id}/{name[:2]}/{name}'

    def process(self):
        now = time.time()
        lease = uuid.uuid4().hex
        with closing(sqlite3.connect(self.archive.database, timeout=15)) as db, db:
            if not db.execute('SELECT 1 FROM objects WHERE ready=0 AND due<=? LIMIT 1', (now,)).fetchone():
                return False
            row = db.execute('''UPDATE objects SET lease=?, due=? WHERE name=(
                SELECT name FROM objects WHERE ready=0 AND due<=? ORDER BY due LIMIT 1)
                RETURNING name, attempts''', (lease, now + 1800, now)).fetchone()
        if not row:
            return False
        name, attempts = row
        path = self.archive.root / name[:2] / name
        try:
            with path.open('rb') as stream:
                digest = hashlib.file_digest(stream, 'sha256').hexdigest()
            if digest != name.split('.')[0]:
                raise OSError('invalid staged file')
            self.cloud.backend.upload_file(self.key(name), str(path), mimetypes.guess_type(name)[0],
                                           cache_control='private, no-store', sha256=digest, private=True)
        except Exception as exc:
            LOG.error('Reference OSS retry %s (%s)', name[:12], type(exc).__name__)
            with closing(sqlite3.connect(self.archive.database, timeout=15)) as db, db:
                db.execute('UPDATE objects SET attempts=attempts+1,due=? WHERE name=? AND lease=?',
                           (time.time() + min(3600, 10 * 2**min(attempts, 9)), name, lease))
            return True
        with closing(sqlite3.connect(self.archive.database, timeout=15)) as db, db:
            done = db.execute('UPDATE objects SET ready=1 WHERE name=? AND lease=?', (name, lease)).rowcount
        if done:
            path.unlink(missing_ok=True)
        return True

    def cleanup_ready(self):
        # A crash after the ready commit but before unlink must not leave a permanent copy.
        with closing(sqlite3.connect(self.archive.database, timeout=15)) as db:
            for path in self.archive.root.glob('[0-9a-f][0-9a-f]/*'):
                if (not re.fullmatch(r'[a-f0-9]{64}\.[a-z0-9]{1,11}', path.name)
                        or path.parent.is_symlink() or path.parent.name != path.name[:2]):
                    continue
                if db.execute('SELECT 1 FROM objects WHERE ready=1 AND name=?', (path.name,)).fetchone():
                    path.unlink(missing_ok=True)

    def run(self):
        cleanup_at = 0
        while not self.stop.is_set():
            try:
                if time.monotonic() >= cleanup_at:
                    cleanup_at = time.monotonic() + 3600
                    self.cleanup_ready()
                if self.process():
                    continue
            except Exception as exc:
                LOG.error('Reference worker: %s', type(exc).__name__)
            self.stop.wait(10)

    def signed(self, name):
        with closing(sqlite3.connect(self.archive.database, timeout=5)) as db:
            row = db.execute('SELECT ready FROM objects WHERE name=?', (name,)).fetchone()
        if not row:
            raise web.HTTPNotFound()
        if not row[0]:
            raise web.HTTPServiceUnavailable(text='Reference upload pending', headers={'Retry-After':'60'})
        backend = self.cloud.backend
        request = backend.oss.GetObjectRequest(bucket=self.cloud.config.bucket, key=self.key(name))
        return backend.client.presign(request, expires=timedelta(minutes=15)).url

    def handler(self, is_admin):
        async def serve(request):
            if not request.get('user_id') or not is_admin(request['user_id']):
                raise web.HTTPForbidden()
            url = await asyncio.to_thread(self.signed, request.match_info['name'])
            return web.Response(status=302, headers={'Location':url, 'Cache-Control':'private, no-store',
                                                      'Referrer-Policy':'no-referrer'})
        return serve


def install_reference_archive(instance, scheduler, context_getter, cloud, is_admin):
    config = Path(scheduler).with_name('reference_archive.json')
    if not config.is_file() or cloud is None:
        return
    try:
        settings = json.loads(config.read_text(encoding='utf-8'))
        archive = ReferenceArchive(settings['root'], int(settings.get('reserve_gib', 32)) * 1024**3)
        uploader = ReferenceUploader(archive, cloud)
        instance.routes.get('/account_manager/reference/{name}')(uploader.handler(is_admin))
        instance.input_archive = archive
        instance.account_manager_reference = lambda source: archive.save(context_getter(), source)
        async def shutdown(_app):
            uploader.stop.set()
            archive.downloads.shutdown(wait=False)
        instance.app.on_cleanup.append(shutdown)
        threading.Thread(target=uploader.run, name='reference-oss', daemon=True).start()
    except Exception as exc:
        LOG.error('Reference archive unavailable: %s', type(exc).__name__)
