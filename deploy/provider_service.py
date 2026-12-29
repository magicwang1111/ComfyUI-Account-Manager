"""One plugin per Unix socket. Each call executes once in a disposable process."""
import ipaddress
import os
from pathlib import Path
import re
import socket
import secrets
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
TTL = 10800
NODE = re.compile(r'[a-zA-Z0-9_-]{1,64}(?::[a-zA-Z0-9_-]{1,64}){0,12}')


class Assets:
    """Only opaque handles may cross the worker boundary. Scope them to one job."""
    def __init__(self, folder):
        self.root = Path(folder)

    def issue(self, kind, value):
        require(kind in ('group','asset') and type(value) is str and 0 < len(value) <= 512)
        ref = 'am114-' + kind + '-' + secrets.token_hex(32)
        with (self.root/ref).open('x',encoding='utf8') as dest:
            dest.write(value)
        return ref

    def resolve(self, kind, ref):
        require(kind in ('group','asset') and type(ref) is str and re.fullmatch('am114-'+kind+'-[a-f0-9]{64}',ref))
        source = self.root/ref
        require(not source.is_symlink() and source.is_file() and source.stat().st_size<=2048)
        return source.read_text('utf8')


class Jobs:
    """Deduplicate a call by worker, server-issued job id and execution node.

    No graph submission, approval list or browser credentials are needed here.
    Dynamic nodes added by MediaInput share the same job-local media namespace.
    """
    def __init__(self, key, workers):
        require(key in rpc.PLUGINS and workers and min(workers)>0)
        self.key, self.workers = key, frozenset(workers)
        self.lock = threading.Lock()
        self.jobs = {}

    def reserve(self, uid, obj):
        require(uid in self.workers and set(obj)=={'op','prompt','name','node','size'} and obj['op']=='run')
        prompt, node, name = obj['prompt'], obj['node'], obj['name']
        require(type(prompt) is str and str(uuid.UUID(prompt, version=4)) == prompt)
        require(type(node) is str and len(node)<=160 and NODE.fullmatch(node))
        require(type(name) is str and name in rpc.REMOTE and rpc.route(name)==self.key)
        require(type(obj['size']) is int and 0 < obj['size'] <= rpc.wire.MAX_BYTES)
        with self.lock:
            now = time.monotonic()
            for expired in [p for p, job in self.jobs.items() if job[0] <= now]:
                self.jobs.pop(expired)[1].cleanup()
            job = (uid,prompt)
            if job not in self.jobs:
                require(len(self.jobs)<4096)
                self.jobs[job] = (now+TTL, tempfile.TemporaryDirectory(), set())
            _, directory, used = self.jobs[job]
            require(node not in used and len(used)<512)
            used.add(node)
            return directory.name


def network_policy(event, args):
    if event == 'socket.connect':
        sock, address = args
        require(sock.family == socket.AF_INET)
        ip = ipaddress.IPv4Address(address[0])
        require(address[1] == 443 and ip.is_global and not ip.is_multicast and not ip.is_reserved)


def child(plugin, name, directory):
    import provider_runtime
    sys.addaudithook(network_policy)
    with tempfile.TemporaryDirectory(dir='/tmp') as work:
        registry = rpc.faults.call('setup', 'Initialization failed', provider_runtime.load_registry,
                                   plugin, os.environ['CREDENTIALS_DIRECTORY'], work)
        params = rpc.faults.call('media', 'Invalid media', rpc.wire.load, sys.stdin.buffer, media_dir=work)
        if name == rpc.AGENT:
            import provider_drama
            result = provider_drama.invoke(provider_runtime.PACKAGE, params, Path(work))
        elif plugin == provider_runtime.SEED:
            result = rpc.methods.invoke(registry, name, params, work, assets=Assets(directory))
        else:
            result = rpc.methods.invoke(registry, name, params, work)
        with os.fdopen(int(os.environ['AM114_RESULT_FD']), 'wb') as output:
            rpc.wire.dump(result, output, roots=(work,))


def execute(key, name, directory, source, target):
    env = {k:os.environ[k] for k in ('PATH','LANG','PYTHONPATH','SSL_CERT_FILE','CREDENTIALS_DIRECTORY','AM114_TTS_VOICES',
        'AM114_VIDEO_HOSTS','AM114_UPLOAD_HOSTS','OMP_NUM_THREADS','OPENBLAS_NUM_THREADS','MKL_NUM_THREADS',
        'HF_HUB_OFFLINE','TRANSFORMERS_OFFLINE','IMAGEIO_FFMPEG_EXE') if k in os.environ}
    testing = os.environ.get('AM114_ACCEPTANCE') == '1'
    if testing:
        env['AM114_ACCEPTANCE'] = '1'
    env['AM114_RESULT_FD'] = str(target.fileno())
    source.seek(0)
    subprocess.run([sys.executable, '-B', '-s', str(Path(__file__).resolve()), 'invoke', rpc.PLUGINS[key], name, directory],
                   stdin=source, stdout=subprocess.DEVNULL, stderr=None if testing else subprocess.DEVNULL, env=env,
                   pass_fds=(target.fileno(),), check=True, timeout=rpc.TIMEOUT)


def serve(conn, jobs, capacity):
    started = False
    try:
        conn.settimeout(45)
        uid = struct.unpack('3i',conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,12))[1]
        require(uid in jobs.workers)
        with conn.makefile('rb') as stream:
            obj = rpc.receive(stream)
            directory = jobs.reserve(uid,obj)
            with capacity, tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as target:
                rpc.send(conn, {'status':'send'})
                rpc.transfer(stream, source, obj['size'])
                require(stream.read(1)==b'')
                started = True
                print('invoke', obj['prompt'], obj['node'], obj['name'], flush=True)
                execute(jobs.key, obj['name'], directory, source, target)
                size = target.seek(0, 2)
                require(0 < size <= rpc.wire.MAX_BYTES)
                rpc.send(conn, dict(status='ok',size=size))
                target.seek(0)
                conn.sendfile(target)
                print('delivered', obj['prompt'], obj['node'], flush=True)
    except Exception as exc:
        code = rpc.faults.classify(exc)
        if started:
            print('unconfirmed', obj['prompt'], obj['node'], code, flush=True)
        try:
            rpc.send(conn, {'status':'failed', 'code':code})
        except OSError:
            pass
    finally:
        conn.close()


def main(key):
    require(int(os.environ.pop('LISTEN_PID'))==os.getpid() and os.environ.pop('LISTEN_FDS')=='1')
    endpoint = socket.socket(fileno=3)
    require(endpoint.family==socket.AF_UNIX and endpoint.getsockname()==rpc.endpoint(key))
    jobs = Jobs(key, set(map(int,os.environ['AM114_WORKERS'].split(','))))
    capacity = threading.BoundedSemaphore(3)
    slots = threading.BoundedSemaphore(32)

    def process(conn):
        try:
            serve(conn, jobs, capacity)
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
        try:
            child(sys.argv[2],sys.argv[3],sys.argv[4])
        except Exception as exc:
            if os.getenv('AM114_ACCEPTANCE') == '1':
                raise
            sys.exit(rpc.faults.CODES[rpc.faults.classify(exc)][0])
    else:
        main(sys.argv[1])
