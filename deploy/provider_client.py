"""Private Unix RPC. The employee gateway grants, the named worker consumes once."""
import json
import os
from pathlib import Path
import re
import socket
import struct
import tempfile
import uuid

if __package__:
    from . import provider_methods as methods, provider_wire as wire
else:
    import provider_methods as methods, provider_wire as wire

PLUGINS = {
    'gpt': 'ComfyUI-GPT-image', 'llm': 'ComfyUI-LLM', 'banana': 'ComfyUI-Nanobanana',
    'dream': 'ComfyUI-Seedream', 'tts': 'ComfyUI-TTS', 'seedance': 'ComfyUI-Seedance',
    'kling': 'Comfyui-Kling-Wrapper', 'wan': 'ComfyUI-Wan3.0-API',
}
PREVIEW = {'ComfyUI-Seedance Preview Video':'seedance', 'Comfyui-Kling-Wrapper Preview Video':'kling',
           'Wan 3.0 API Preview Video':'wan'}
HEADER_LIMIT = 65536
TIMEOUT = 1500


def route(name):
    if name in PREVIEW:
        return PREVIEW[name]
    wire.require(name in methods.SUPPORTED)
    if name == 'MiniMaxTextToSpeech':
        return 'tts'
    if name in ('HappyWan Preview Reference To Video', 'Wan 3.0 API Reference To Video'):
        return 'wan'
    for key, plugin in PLUGINS.items():
        if name.startswith(plugin+' '):
            return key
    raise ValueError('Unknown provider')


def enabled():
    keys = set(os.environ.get('AM114_PROVIDERS', '').split(',')) - {''}
    wire.require(keys <= PLUGINS.keys())
    return frozenset(name for name in methods.SUPPORTED | PREVIEW.keys() if route(name) in keys)


def endpoint(key):
    wire.require(key in PLUGINS)
    root = '/run/am114-check' if os.environ.get('AM114_ACCEPTANCE') == '1' else '/run/am114-providers'
    return f'{root}/{key}.sock'


def send(sock, obj):
    data = json.dumps(obj, ensure_ascii=True, allow_nan=False, separators=(',', ':')).encode('ascii')
    wire.require(len(data) <= HEADER_LIMIT)
    sock.sendall(struct.pack('!I',len(data))+data)


def receive(stream):
    size, = struct.unpack('!I', stream.read(4))
    wire.require(0 < size <= HEADER_LIMIT)
    data = stream.read(size)
    wire.require(len(data) == size)
    obj = json.loads(data.decode('ascii'))
    wire.require(type(obj) is dict)
    return obj


def transfer(source, target, size):
    wire.require(type(size) is int and 0 < size <= wire.MAX_BYTES)
    while size:
        data = source.read(min(1 << 20, size))
        wire.require(data and target.write(data) == len(data))
        size -= len(data)


def control(key, message):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(5)
        sock.connect(endpoint(key))
        send(sock, message)
        with sock.makefile('rb') as stream:
            wire.require(receive(stream) == {'status':'ok'})


def authorize(body, worker):
    """Called on a rebuilt, validated graph only. Never trust the browser's job ID."""
    groups = {}
    for node, row in body['prompt'].items():
        name = row['class_type']
        if name in methods.SUPPORTED:
            wire.require(name in enabled())
            groups.setdefault(route(name), {})[node] = name
    if not groups:
        return
    match = re.fullmatch('/run/am114-canvas-([1-9])/editor.sock', str(worker))
    wire.require(match and (match[1]=='9') == (os.environ.get('AM114_ACCEPTANCE')=='1'))
    prompt = body.get('prompt_id') or str(uuid.uuid4())
    for key, nodes in groups.items():
        control(key, dict(op='grant', slot=int(match[1]), prompt=prompt, nodes=nodes))
    body['prompt_id'] = prompt


def invoke(prompt_id, node_id, name, params, *, roots, media_dir):
    try:
        wire.require(name in enabled() and name not in PREVIEW)
        with tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as target:
            wire.dump(params, source, roots=roots)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(45)
                sock.connect(endpoint(route(name)))
                send(sock, dict(op='run', prompt=prompt_id, node=node_id, name=name, size=source.tell()))
                with sock.makefile('rb') as stream:
                    wire.require(receive(stream) == {'status':'send'})
                    source.seek(0)
                    sock.sendfile(source)
                    sock.shutdown(socket.SHUT_WR)
                    sock.settimeout(TIMEOUT+90)
                    reply = receive(stream)
                    wire.require(reply.get('status') == 'ok')
                    transfer(stream, target, reply['size'])
                    target.seek(0)
                    result = wire.load(target, media_dir=media_dir)
                    wire.require(type(result) is tuple and len(result)==len(methods.METHODS[name][2]))
                    return result
    except Exception:
        pass
    raise RuntimeError('外部生成未返回可用结果，请先核对任务状态，避免重复提交。')
