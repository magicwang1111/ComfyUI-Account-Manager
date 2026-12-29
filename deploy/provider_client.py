"""Private API transport. Authentication is the kernel identity of the dedicated worker."""
import json
import os
import socket
import struct
import tempfile

if __package__:
    from . import provider_methods as methods, provider_wire as wire, provider_faults as faults
else:
    import provider_methods as methods, provider_wire as wire, provider_faults as faults

if __package__:
    from .provider_fields import EXTRA
else:
    from provider_fields import EXTRA

PLUGINS = {
    'gpt': 'ComfyUI-GPT-image', 'llm': 'ComfyUI-LLM', 'banana': 'ComfyUI-Nanobanana',
    'dream': 'ComfyUI-Seedream', 'tts': 'ComfyUI-TTS', 'seedance': 'ComfyUI-Seedance',
    'kling': 'Comfyui-Kling-Wrapper', 'wan': 'ComfyUI-Wan3.0-API',
}
PREVIEW = {'ComfyUI-Seedance Preview Video':'seedance', 'Comfyui-Kling-Wrapper Preview Video':'kling',
           'Wan 3.0 API Preview Video':'wan'}
AGENT = 'ComfyUI-LLM Qwen Agent'
CONCAT = 'ComfyUI-LLM Timestamp Concat'
REMOTE = methods.SUPPORTED | {AGENT} | frozenset(EXTRA)
HEADER_LIMIT = 65536
TIMEOUT = 3900


def route(name):
    if name in EXTRA:
        return EXTRA[name][0]
    if name in PREVIEW:
        return PREVIEW[name]
    wire.require(name in REMOTE)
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
    names = frozenset(name for name in REMOTE | PREVIEW.keys() if route(name) in keys)
    return names | {CONCAT} if keys & {'wan','seedance','kling'} else names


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


def exchange(prompt_id, node_id, name, source, target):
    """One exchange only, with private seekable files. The owner decides how to persist it."""
    wire.require(name in REMOTE)
    size = source.seek(0, 2)
    wire.require(0 < size <= wire.MAX_BYTES)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(TIMEOUT+90)
        sock.connect(endpoint(route(name)))
        send(sock, dict(op='run', prompt=prompt_id, node=node_id, name=name, size=size))
        with sock.makefile('rb') as stream:
            wire.require(receive(stream) == {'status':'send'})
            source.seek(0)
            sock.sendfile(source)
            sock.shutdown(socket.SHUT_WR)
            reply = receive(stream)
            if reply.get('status') == 'failed':
                raise faults.Failure('Provider call failed', reply.get('code'))
            wire.require(reply.get('status') == 'ok')
            transfer(stream, target, reply['size'])


def invoke(prompt_id, node_id, name, params, *, roots, media_dir):
    try:
        wire.require(name in REMOTE)
        with tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as target:
            faults.call('media', 'Cannot encode input', wire.dump, params, source, roots=roots)
            exchange(prompt_id, node_id, name, source, target)
            target.seek(0)
            result = wire.load(target, media_dir=media_dir)
            wire.require(type(result) is tuple and len(result)==(EXTRA[name][1] if name in EXTRA else 3 if name==AGENT else len(methods.METHODS[name][2])))
            return result
    except Exception as exc:
        code = faults.classify(exc)
    raise RuntimeError(faults.public_message(code))
