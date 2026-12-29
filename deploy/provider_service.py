"""One plugin per Unix socket. Each call executes once in a disposable process."""
import ipaddress
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid

if __package__:
    from . import provider_client as rpc
else:
    import provider_client as rpc

require = rpc.wire.require
TTL = 1800
NODE = re.compile(r'[a-zA-Z0-9_-]{1,64}(?::[a-zA-Z0-9_-]{1,64}){0,12}')


class Grants:
    def __init__(self, key, gateway, workers):
        require(key in rpc.PLUGINS and gateway > 0 and workers and min(workers.values()) > 0)
        require(gateway not in workers.values() and len(set(workers.values())) == len(workers))
        self.key, self.gateway, self.workers = key, gateway, workers
        self.lock = threading.Lock()
        self.jobs = {}

    def accept(self, uid, obj):
        prompt = obj['prompt']
        require(type(prompt) is str and str(uuid.UUID(prompt, version=4)) == prompt)
        with self.lock:
            now = time.monotonic()
            for expired in [p for p, job in self.jobs.items() if job[0] <= now]:
                del self.jobs[expired]
            if obj['op'] == 'grant':
                require(uid == self.gateway and set(obj) == {'op','slot','prompt','nodes'})
                slot, nodes = obj['slot'], obj['nodes']
                require(type(slot) is int and slot in self.workers and prompt not in self.jobs and len(self.jobs)<4096)
                require(type(nodes) is dict and 1<=len(nodes)<=256)
                for node, name in nodes.items():
                    require(type(node) is str and len(node)<=160 and NODE.fullmatch(node))
                    require(type(name) is str and name in rpc.methods.SUPPORTED and rpc.route(name)==self.key)
                self.jobs[prompt] = (now+TTL, self.workers[slot], dict(nodes))
                return False
            require(obj['op']=='run' and set(obj)=={'op','prompt','name','node','size'})
            require(type(obj['size']) is int and 0 < obj['size'] <= rpc.wire.MAX_BYTES)
            _, owner, nodes = self.jobs[prompt]
            node, name = obj['node'], obj['name']
            require(uid == owner and type(name) is str and nodes.get(node)==name)
            del nodes[node]  # An interrupted or failed call must never be silently replayed.
            return True


def network_policy(event, args):
    if event == 'socket.connect':
        sock, address = args
        require(sock.family == socket.AF_INET)
        ip = ipaddress.IPv4Address(address[0])
        require(address[1] == 443 and ip.is_global and not ip.is_multicast and not ip.is_reserved)


def child(plugin, name):
    import provider_runtime
    sys.addaudithook(network_policy)
    with tempfile.TemporaryDirectory(dir='/tmp') as work:
        registry = provider_runtime.load_registry(plugin, os.environ['CREDENTIALS_DIRECTORY'], work)
        params = rpc.wire.load(sys.stdin.buffer, media_dir=work)
        result = rpc.methods.invoke(registry, name, params, work)
        with os.fdopen(int(os.environ['AM114_RESULT_FD']), 'wb') as output:
            rpc.wire.dump(result, output, roots=(work,))


def execute(key, name, source, target):
    env = {k:os.environ[k] for k in ('PATH','LANG','PYTHONPATH','CREDENTIALS_DIRECTORY','AM114_TTS_VOICES',
        'AM114_VIDEO_HOSTS','AM114_UPLOAD_HOSTS','OMP_NUM_THREADS','OPENBLAS_NUM_THREADS','MKL_NUM_THREADS',
        'HF_HUB_OFFLINE','TRANSFORMERS_OFFLINE','IMAGEIO_FFMPEG_EXE') if k in os.environ}
    env['AM114_RESULT_FD'] = str(target.fileno())
    source.seek(0)
    subprocess.run([sys.executable, '-B', '-s', str(Path(__file__).resolve()), 'invoke', rpc.PLUGINS[key], name],
                   stdin=source, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
                   pass_fds=(target.fileno(),), check=True, timeout=rpc.TIMEOUT)


def serve(conn, grants, capacity):
    started = False
    try:
        conn.settimeout(45)
        uid = struct.unpack('3i',conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,12))[1]
        require(uid in grants.workers.values() or uid==grants.gateway)
        with conn.makefile('rb') as stream:
            obj = rpc.receive(stream)
            if not grants.accept(uid, obj):
                rpc.send(conn, {'status':'ok'})
                return
            with capacity, tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as target:
                rpc.send(conn, {'status':'send'})
                rpc.transfer(stream, source, obj['size'])
                require(stream.read(1)==b'')
                started = True
                print('invoke', obj['prompt'], obj['node'], obj['name'], flush=True)
                execute(grants.key, obj['name'], source, target)
                size = target.seek(0, 2)
                require(0 < size <= rpc.wire.MAX_BYTES)
                rpc.send(conn, dict(status='ok',size=size))
                target.seek(0)
                conn.sendfile(target)
                print('delivered', obj['prompt'], obj['node'], flush=True)
    except Exception:
        if started:
            print('unconfirmed', obj['prompt'], obj['node'], flush=True)
        try:
            rpc.send(conn, {'status':'failed'})
        except OSError:
            pass
    finally:
        conn.close()


def main(key):
    require(int(os.environ.pop('LISTEN_PID'))==os.getpid() and os.environ.pop('LISTEN_FDS')=='1')
    endpoint = socket.socket(fileno=3)
    require(endpoint.family==socket.AF_UNIX and endpoint.getsockname()==rpc.endpoint(key))
    workers = dict(tuple(map(int,pair.split(':'))) for pair in os.environ['AM114_WORKERS'].split(','))
    grants = Grants(key, int(os.environ['CANVAS_GATEWAY_UID']), workers)
    capacity = threading.BoundedSemaphore(3)
    slots = threading.BoundedSemaphore(32)

    def process(conn):
        try:
            serve(conn, grants, capacity)
        finally:
            slots.release()

    while True:
        conn,_ = endpoint.accept()
        if slots.acquire(blocking=False):
            threading.Thread(target=process,args=(conn,),daemon=True).start()
        else:
            conn.close()


if __name__ == '__main__':
    if sys.argv[1] == 'invoke':
        child(sys.argv[2],sys.argv[3])
    else:
        main(sys.argv[1])
