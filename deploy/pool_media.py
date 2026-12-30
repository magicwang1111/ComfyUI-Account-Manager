"""Bounded, job-local media transfer between private ComfyUI workspaces on 114."""
import asyncio
from contextlib import contextmanager
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import re
import secrets
import stat
import struct
from urllib.parse import parse_qsl, urlencode

from aiohttp import web

if __package__:
    from . import business_nodes as nodes, canvas_media as media
else:
    import business_nodes as nodes
    import canvas_media as media

MAX_RECORD = 32 << 20
MAX_FILES = 4096
MAX_TOTAL = 8 << 30
BLOCK = 256 << 10


def check(ok):
    if not ok:
        raise ValueError('Invalid job transfer')


def parts(name, *, private=()):
    if private:
        check(type(name) is str and re.fullmatch(r'[a-f0-9]{64}\.(req|ret|memo)', name)
              and name.rsplit('.', 1)[1] in private)
        return [name]
    check(type(name) is str and 0 < len(name) <= 512)
    path = name.split('/')
    check(len(path) <= 6 and all(media.safe(part) and len(part.encode()) <= 255 for part in path))
    check('.' in path[-1] and path[-1].rsplit('.', 1)[1].lower() in media.TYPES)
    return path


def candidates(graph,value):
    if isinstance(value,str):
        yield value
    elif nodes.linked(value):
        for node in nodes.active_graph(graph,[value[0]]).values():
            for candidate in node['inputs'].values():
                if isinstance(candidate,str):
                    yield candidate


def inputs(graph, root, targets=None):
    """Use only references accepted by business_nodes.check_prompt, never the whole input tree."""
    names = set()
    for node in nodes.active_graph(graph, targets).values():
        kind, fields = node['class_type'], node['inputs']
        if kind in nodes.LOADERS:
            field, ext = nodes.LOADERS[kind]
            value = fields[field]
            if not nodes.linked(value):
                names.add(value)
                continue
            # Only stage concrete filenames supplied by upstream nodes.
            for source_node in nodes.active_graph(graph, [value[0]]).values():
                for candidate in source_node['inputs'].values():
                    if nodes.valid_upload(candidate, ext) and (root / candidate).is_file():
                        nodes.check_file(root, value[0], field, candidate, ext)
                        names.add(candidate)
        elif kind in ('TencentMPSVideoEnhance','VolcengineVideoEnhance','LASVideoSuperResolution',
                      'Tencent Subtitle Burn','TencentSubtitleBurn'):
            for field in ('local_video','video_file','video_url'):
                for value in candidates(graph,fields.get(field)):
                    if isinstance(fields.get(field),list) and not (nodes.valid_upload(value,'mp4') and (root/value).is_file()):
                        continue
                    if nodes.valid_upload(value,'mp4') and value.rsplit('.',1)[-1].lower() in nodes.FORMATS['mp4']:
                        nodes.check_file(root,kind,field,value,'mp4')
                        names.add(value)
        elif kind == 'MediaInput.Files':
            for raw in candidates(graph,fields.get('manifest')):
                try:
                    rows=json.loads(raw)['items']
                    files=[i['file'] for i in rows if i['file']]
                except (ValueError,KeyError,TypeError,RecursionError):
                    continue
                for filename in files:
                    if nodes.valid_upload(filename,None):
                        names.add(filename)
        elif kind == 'Load Image Batch':
            selectors=fields.get('folder'),fields.get('pattern','*')
            patterns=set(candidates(graph,selectors[1]))
            for value in set(candidates(graph,selectors[0])):
                folder=value.removesuffix(' [input]')
                if not folder or nodes.unsafe_path(folder):
                    continue
                try:
                    prefix=[] if folder=='input' else media.folders(folder)
                except web.HTTPForbidden:
                    continue
                # Resolve only explicitly referenced folders under this account.
                try:
                    with media.directory(root,prefix) as fd, os.scandir(fd) as entries:
                        for entry in entries:
                            if (entry.is_file(follow_symlinks=False) and media.safe(entry.name)
                                    and entry.name.rpartition('.')[2].lower() in media.IMAGE
                                    and any(fnmatchcase(entry.name,p or '*') for p in patterns)):
                                names.add('/'.join([*prefix,entry.name]))
                                check(len(names)<=MAX_FILES)
                except (FileNotFoundError,NotADirectoryError):
                    if not nodes.linked(selectors[0]):
                        raise
    return [('input', name) for name in sorted(names)]


def outputs(root):
    for kind in ('output', 'temp'):
        folder = root / kind
        for base, dirs, files in os.walk(folder, followlinks=False):
            dirs[:] = [name for name in dirs if media.safe(name)]
            for name in files:
                if media.safe(name) and name.rpartition('.')[2].lower() in media.TYPES:
                    yield kind, (Path(base) / name).relative_to(folder).as_posix()


@contextmanager
def source(root, name, *, private=()):
    path = parts(name, private=private)
    with media.directory(root, path[:-1]) as fd:
        handle = os.open(path[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    with os.fdopen(handle, 'rb') as stream:
        info = os.fstat(handle)
        check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= ((512 << 20) if private else media.MAX_FILE))
        yield stream, info.st_size


def location(root, kind, continuation):
    return root / kind if kind == 'input' or continuation is None else continuation / kind


def manifest(root, files, continuation=None):
    rows, total = [], 0
    for kind, name in files:
        private = ('req', 'ret', 'memo') if kind == 'private' else ()
        check(kind in ('input', 'output', 'temp') or private and continuation is not None)
        with source(location(root, kind, continuation), name, private=private) as (_, size):
            total += size
            check(len(rows) < MAX_FILES and total <= MAX_TOTAL)
            rows.append([kind, name, size])
    return rows


async def send(request, root, files, record, *, continuation=None):
    rows = await asyncio.to_thread(manifest, root, files, continuation)
    payload = json.dumps([record, rows], ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()
    check(0 < len(payload) <= MAX_RECORD)
    reply = web.StreamResponse(headers={'Content-Type': 'application/octet-stream'})
    reply.content_length = 4 + len(payload) + sum(row[2] for row in rows)
    await reply.prepare(request)
    await reply.write(struct.pack('!I', len(payload)) + payload)
    for kind, name, length in rows:
        private = ('req', 'ret', 'memo') if kind == 'private' else ()
        with source(location(root, kind, continuation), name, private=private) as (stream, size):
            check(size == length)
            while size:
                block = await asyncio.to_thread(stream.read, min(BLOCK, size))
                check(block)
                await reply.write(block)
                size -= len(block)
    await reply.write_eof()
    return reply


async def receive(stream, root, allowed, *, prefix=(), private=(), durable=False, output_prefix=None):
    length, = struct.unpack('!I', await stream.readexactly(4))
    check(0 < length <= MAX_RECORD)
    record, rows = json.loads(await stream.readexactly(length))
    check(type(record) is dict and type(rows) is list and len(rows) <= MAX_FILES)
    seen, total = set(), 0
    for kind, name, size in rows:
        internal = kind == 'private'
        check((not internal and kind in allowed or internal and private and not prefix)
              and type(size) is int and 0 < size <= ((512 << 20) if internal else media.MAX_FILE))
        path = parts(name, private=private if internal else ())
        total += size
        check(total <= MAX_TOTAL and (kind, name) not in seen)
        seen.add((kind, name))
        base = output_prefix if kind == 'output' and output_prefix is not None else prefix
        with media.directory(root / kind, [*base, *path[:-1]], create=True) as fd:
            tmp = '.' + secrets.token_hex(16)
            handle = os.open(tmp, os.O_EXCL | os.O_CREAT | os.O_NOFOLLOW | os.O_WRONLY, 0o600, dir_fd=fd)
            try:
                with os.fdopen(handle, 'wb') as dst:
                    while size:
                        block = await stream.readexactly(min(BLOCK, size))
                        await asyncio.to_thread(dst.write, block)
                        size -= len(block)
                    if durable:
                        await asyncio.to_thread(dst.flush)
                        await asyncio.to_thread(os.fsync, dst.fileno())
                # Destination is always inside this specific job's private tree. A retry of
                # delivery may replace its own partial bundle, never another job's output.
                os.replace(tmp, path[-1], src_dir_fd=fd, dst_dir_fd=fd)
                if durable:
                    await asyncio.to_thread(os.fsync, fd)
            finally:
                try:
                    os.unlink(tmp, dir_fd=fd)
                except FileNotFoundError:
                    pass
    check(not await stream.read(1))
    return record


def published(value, job, output_prefix=None):
    """Preserve ComfyUI descriptors and provider preview links, even for equal filenames."""
    if type(value) is list:
        return [published(v, job, output_prefix) for v in value]
    if type(value) is not dict:
        return value
    result = {k: published(v, job, output_prefix) for k, v in value.items()}
    if value.get('type') in ('output', 'temp') and type(value.get('filename')) is str:
        folder = value.get('subfolder') or ''
        base = output_prefix if output_prefix and value['type'] == 'output' else job
        result['subfolder'] = base + ('/' + folder if folder else '')
    if type(value.get('video_url')) is list:
        links = []
        for link in value['video_url']:
            if type(link) is str and link.startswith('/api/view?'):
                query = dict(parse_qsl(link.split('?', 1)[1], keep_blank_values=True))
                if query.get('type') in ('output', 'temp') and 'filename' in query:
                    link = '/api/view?' + urlencode(published(query, job, output_prefix))
            links.append(link)
        result['video_url'] = links
    return result
