"""Read-only view of the reviewed node metadata from the production canvas."""
import asyncio
import json
import re
import time

import aiohttp
from aiohttp import web

SOCKET = '/run/am114-canvas-1/editor.sock'
LIMIT = 4 << 20


def label(value, default=''):
    if (not isinstance(value, str) or not 1 <= len(value) <= 160 or not value.isprintable()
            or re.search(r'[/\\<>]|\.{2}|[A-Za-z]:|@', value)):
        return default
    return value.strip() or default


def category(value):
    if not isinstance(value, str) or len(value) > 160:
        return ''
    parts = value.split('/')
    if len(parts) > 6 or not all(label(part) for part in parts):
        return ''
    return ' › '.join(part.strip() for part in parts)


def extract(payload, legacy=False):
    if not isinstance(payload, dict):
        raise ValueError()
    rows = payload if legacy else payload.get('nodes')
    if not isinstance(rows, dict if legacy else list) or not 1 <= len(rows) <= 5000:
        raise ValueError()
    result = []
    for key, row in (rows.items() if legacy else enumerate(rows)):
        if not isinstance(row, dict):
            raise ValueError()
        name = label(key if legacy else row.get('name'))
        if not name:
            raise ValueError()
        source = row.get('python_module') if legacy else row.get('source')
        if isinstance(source, str) and source.startswith('custom_nodes.'):
            source = source[len('custom_nodes.'):]
        mode = None if legacy else row.get('mode')
        result.append(dict(name=name, display=label(row.get('display_name' if legacy else 'display'), name),
                           source=label(source, '未知来源'), category=category(row.get('category')),
                           output=row.get('output_node' if legacy else 'output') is True,
                           mode=mode if mode in ('gateway', 'cpu', 'provider') else 'unknown'))
    return {'nodes': result, 'legacy': legacy, 'generated_at': time.time()}


async def read_registry():
    timeout = aiohttp.ClientTimeout(total=6, connect=2)
    async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=SOCKET), timeout=timeout,
                                     auto_decompress=False, cookie_jar=aiohttp.DummyCookieJar()) as client:
        for legacy, route in [(False, '/am114/nodes'), (True, '/api/object_info')]:
            async with client.get('http://localhost' + route, allow_redirects=False,
                                  headers={'Accept-Encoding': 'identity'}) as response:
                if not legacy and response.status in (404, 405):
                    continue
                if (response.status != 200 or response.content_type != 'application/json'
                        or response.headers.get('Content-Encoding') or (response.content_length or 0) > LIMIT):
                    raise ValueError()
                body = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    if len(body) + len(chunk) > LIMIT:
                        raise ValueError()
                    body.extend(chunk)
                return extract(json.loads(body), legacy)


async def nodes(request):
    try:
        return web.json_response(await read_registry())
    except (aiohttp.ClientError, OSError, asyncio.TimeoutError, ValueError, RecursionError):
        return web.json_response({'error': 'node_registry_unavailable'}, status=503)
