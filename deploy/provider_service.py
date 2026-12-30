"""One plugin per Unix socket. Each call executes once in a disposable process."""
from contextlib import contextmanager
import ipaddress
import os
from pathlib import Path
import re
import socket
import secrets
import stat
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
HAPPY = 'HappyWan Preview Reference To Video'
OMNI = rpc.methods.OMNI
ARK_ID = re.compile(r'cgt-[a-zA-Z0-9_-]{1,156}')
WAN_ID = re.compile('[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')


def receipt_path(root, uid, prompt, node):
    require(type(uid) is int and 0 < uid < 2**32)
    require(type(prompt) is str and str(uuid.UUID(prompt, version=4)) == prompt)
    require(type(node) is str and len(node) <= 160 and NODE.fullmatch(node))
    # Dots are not valid in node IDs. Keep subgraph IDs distinct from top-level IDs.
    return root / f"{uid}.{prompt}.{node.replace(':', '.')}.task"


@contextmanager
def reserve_receipt(uid, prompt, node, key='wan'):
    require(key in ('wan', 'seedance'))
    root = Path(os.environ['STATE_DIRECTORY'])
    expected = ('am114-check-' if os.getenv('AM114_ACCEPTANCE') == '1' else 'am114-providers-') + key
    require(root == Path('/var/lib') / expected and root.resolve(strict=True) == root)
    info = root.stat()
    require(info.st_uid == os.geteuid() != 0 and stat.S_IMODE(info.st_mode) == 0o700)
    path = receipt_path(root, uid, prompt, node)
    # A zero-length marker means that acceptance is unknown. Never reuse it.
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        parent = os.open(root, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
        yield fd
    finally:
        os.close(fd)


def capture_submission(native, fd, name=HAPPY):
    """Record the acknowledged task ID before polling in this single-call child."""
    require(name in (HAPPY, OMNI))
    if name == OMNI:
        submit, pattern = native.submit_video_generation, ARK_ID
    else:
        submit, pattern = native.create_video, WAN_ID
    attempted = False

    def create(*args, **kwargs):
        nonlocal attempted
        require(not attempted and os.fstat(fd).st_size == 0)
        attempted = True
        result = submit(*args, **kwargs)
        task = result.get('id') if name == OMNI and isinstance(result, dict) else getattr(result, 'task_id', None)
        if type(task) is str and pattern.fullmatch(task):
            try:
                if os.write(fd, task.encode('ascii')) == len(task):
                    os.fsync(fd)
                    os.write(fd, b'\n')
                    os.fsync(fd)
            except OSError:
                # The provider already accepted it. Let the original call deliver its video.
                pass
        return result

    if name == OMNI:
        native.submit_video_generation = create
    else:
        native.create_video = create



def ark_event(stage, status, data, request_id=''):
    """Private diagnostic projection. Never persist inputs, URLs or free-form error text."""
    data = data if isinstance(data, dict) else {}
    meta = data.get('ResponseMetadata') or {}
    error = data.get('error') or meta.get('Error') or {}
    code = error.get('code') or error.get('Code') or ''
    msg = str(error.get('message') or error.get('Message') or '')[:4096]
    rid = request_id or data.get('request_id') or meta.get('RequestId') or ''
    if not rid:
        match = re.search(r'(?i)request[ _-]?id\s*[:=]\s*([a-z0-9_-]{12,100})', msg)
        rid = match[1] if match else ''
    record = {'stage':stage}
    if type(status) is int and 100 <= status <= 599:
        record['http'] = status
    if isinstance(code, str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{1,95}', code):
        record['code'] = code
    if isinstance(rid,str) and re.fullmatch(r'[a-zA-Z0-9_-]{12,100}',rid):
        record['request_id'] = rid
    if data.get('status') in ('queued','running','failed','succeeded','cancelled','expired'):
        record['status'] = data['status']
    usage = data.get('usage') or {}
    for key in ('completion_tokens','total_tokens'):
        if type(usage.get(key)) is int:
            record[key] = usage[key]
    if error:
        text = (str(code)+' '+msg).lower()
        record['fields'] = [k for k in ('duration','ratio','resolution','model','asset','image','audio','video','prompt','content','omni_reference_task_type','watermark','generate_audio','output_format') if re.search(r'(?<![a-z])'+k+r'(?![a-z])',text)]
        index = re.search(r'content\[([0-9]{1,3})\]',text)
        if index:
            record['content_index'] = int(index[1])
        for pattern, reason in [(r'video editing.*duration.*must be -1','editduration'),
                (r'ratio.*adaptive','adaptive_ratio'),(r'tasktypemismatch','task_type_mismatch'),
                (r'face|real.person|portrait','portrait'),(r'sensitive|moderation|riskcontrol','moderation'),
                (r'not found|notfound|does not exist','not_found'),(r'permission|accessdenied','permission'),
                (r'exceed|too many|maximum','limit'),(r'unsupported|not support','unsupported'),
                (r'invalidparameter|invalid parameter','invalid_parameter')]:
            if re.search(pattern,text):
                record['reason'] = reason
                break
    return record




def ark_failure(row):
    if row.get('http') not in (400,422) and row.get('status') != 'failed':
        return None
    fallback = 'arkpoll' if row['stage']=='poll' else 'arkcreate'
    return {'editduration':'editduration','adaptive_ratio':'arkratio','task_type_mismatch':'arkmode',
            'portrait':'arkface','moderation':'arkreview','limit':'arklimit','unsupported':'arkformat',
            'invalid_parameter':'arkparam','not_found':'arkasset' if 'asset' in row.get('fields',[]) else fallback}.get(row.get('reason'),fallback)


def observe_ark(native, fd):
    import json
    def record(*args):
        try:
            row = ark_event(*args)
            os.write(fd, (json.dumps(row, separators=(',',':'))+'\n').encode())
            os.fsync(fd)
            return ark_failure(row)
        except Exception:
            # An observation failure must never retry a paid operation.
            pass
    request = native.Client.request
    def observed(client, method, path, **kwargs):
        stage = 'create' if method == 'POST' else 'poll'
        try:
            result = request(client, method, path, **kwargs)
        except Exception as exc:
            code = record(stage, getattr(exc,'status_code',None), getattr(exc,'payload',None), getattr(exc,'am114_request_id',''))
            if code:
                raise rpc.faults.Failure('Ark request failed', code) from None
            raise
        if stage == 'create' or (isinstance(result,dict) and result.get('status') not in ('queued','running')):
            code = record(stage, 200, result)
            if code:
                raise rpc.faults.Failure('Ark generation failed', code)
        return result
    native.Client.request = observed
    errors = request.__globals__.get('VideoAPIError')
    if errors is not None:
        original = errors.from_response
        def from_response(cls, response):
            exc = original(response)
            exc.am114_request_id = response.headers.get('x-request-id') or response.headers.get('x-tt-logid','')
            return exc
        errors.from_response = classmethod(from_response)
    collect = native._collect_seedance_25_reference_content
    def references(*args, **kwargs):
        try:
            return collect(*args, **kwargs)
        except Exception as exc:
            err = exc.__cause__ or exc
            record('references',getattr(err,'status_code',None),getattr(err,'response',None))
            if rpc.faults.classify(exc) in ('unknown','request'):
                raise rpc.faults.Failure('Asset lookup failed','arkref') from None
            raise
    native._collect_seedance_25_reference_content = references


def saved_receipt(fd, name):
    try:
        if name == HAPPY:
            return os.fstat(fd).st_size == 37
        data = os.pread(fd, 162, 0)
        return data.endswith(b'\n') and bool(ARK_ID.fullmatch(data[:-1].decode('ascii')))
    except (OSError, UnicodeDecodeError):
        return False


class Assets:
    """Only opaque handles may cross the worker boundary. Scope them to one job."""
    def __init__(self, folder):
        self.root = Path(folder)

    def issue(self, kind, value):
        require(kind in ('group','asset','ticket','voice','content','request') and type(value) is str and 0 < len(value) <= (128 << 20 if kind in ('request','content') else 512))
        ref = 'am114-' + kind + '-' + secrets.token_hex(32)
        with (self.root/ref).open('x',encoding='utf8') as dest:
            dest.write(value)
        return ref

    def resolve(self, kind, ref):
        require(kind in ('group','asset','ticket','voice','content','request') and type(ref) is str and re.fullmatch('am114-'+kind+'-[a-f0-9]{64}',ref))
        source = self.root/ref
        require(not source.is_symlink() and source.is_file() and source.stat().st_size <= (128 << 20 if kind in ('request','content') else 2048))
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
    if name == 'ComfyUI-LLM Agent SDK':
        require(plugin == 'ComfyUI-LLM' and Path('/agent-sdk/agents').is_dir())
        # Preload the service's native media libraries before the SDK overlay.
        import numpy, av, PIL.Image
        sys.path.insert(0,'/agent-sdk')
        os.environ['OPENAI_AGENTS_DISABLE_TRACING'] = '1'
    import provider_runtime
    if 'AM114_API_AUDIT' in os.environ:
        import provider_audit
        provider_audit.install(name)
    sys.addaudithook(network_policy)
    with tempfile.TemporaryDirectory(dir='/tmp') as work:
        if name in rpc.HANDLERS:
            import provider_native
            result = provider_native.invoke(name, plugin, Path(work), Assets(directory))
            with os.fdopen(int(os.environ['AM114_RESULT_FD']), 'wb') as output:
                rpc.wire.dump(result, output, roots=(work,))
            return
        registry = rpc.faults.call('setup', 'Initialization failed', provider_runtime.load_registry,
                                   plugin, os.environ['CREDENTIALS_DIRECTORY'], work)
        params = rpc.faults.call('media', 'Invalid media', rpc.wire.load, sys.stdin.buffer, media_dir=work)
        if name == HAPPY:
            require(plugin == provider_runtime.WAN)
            native = sys.modules[provider_runtime.PACKAGE + '.happywan_nodes']
            capture_submission(native.HappyWanClient, int(os.environ['AM114_RECEIPT_FD']))
        elif name == OMNI:
            require(plugin == provider_runtime.SEED)
            native = sys.modules[provider_runtime.PACKAGE + '.nodes']
            observe_ark(native, int(os.environ['AM114_DIAG_FD']))
            capture_submission(native, int(os.environ['AM114_RECEIPT_FD']), name)
        if name in rpc.EXTRA:
            import provider_extra
            result = provider_extra.invoke(provider_runtime.PACKAGE, name, params, Path(work))
        elif name == rpc.AGENT:
            import provider_drama
            result = provider_drama.invoke(provider_runtime.PACKAGE, params, Path(work))
        elif plugin == provider_runtime.SEED:
            result = rpc.methods.invoke(registry, name, params, work, assets=Assets(directory))
        else:
            result = rpc.methods.invoke(registry, name, params, work)
        with os.fdopen(int(os.environ['AM114_RESULT_FD']), 'wb') as output:
            rpc.wire.dump(result, output, roots=(work,))


def execute(key, name, directory, source, target, receipt_fd=None, audit_context=None):
    env = {k:os.environ[k] for k in ('PATH','LANG','PYTHONPATH','SSL_CERT_FILE','CREDENTIALS_DIRECTORY','AM114_TTS_VOICES',
        'AM114_VIDEO_HOSTS','AM114_UPLOAD_HOSTS','OMP_NUM_THREADS','OPENBLAS_NUM_THREADS','MKL_NUM_THREADS',
        'HF_HUB_OFFLINE','TRANSFORMERS_OFFLINE','IMAGEIO_FFMPEG_EXE') if k in os.environ}
    testing = os.environ.get('AM114_ACCEPTANCE') == '1'
    if testing:
        env['AM114_ACCEPTANCE'] = '1'
    if not testing and audit_context:
        env['AM114_API_AUDIT'] = ','.join(map(str, audit_context))
    env['AM114_RESULT_FD'] = str(target.fileno())
    fds = (target.fileno(),)
    if receipt_fd is not None:
        require((key, name) in (('wan', HAPPY), ('seedance', OMNI)))
        env['AM114_RECEIPT_FD'] = str(receipt_fd)
        fds += (receipt_fd,)
    if name == OMNI:
        path = Path(os.readlink('/proc/self/fd/'+str(receipt_fd)))
        require(path.parent == Path(os.environ['STATE_DIRECTORY']) and path.suffix == '.task')
        with path.with_suffix('.jsonl').open('xb') as audit:
            os.fchmod(audit.fileno(),0o600)
            env['AM114_DIAG_FD'] = str(audit.fileno())
            return run_child(key,name,directory,source,env,fds+(audit.fileno(),),testing)
    return run_child(key,name,directory,source,env,fds,testing)


def run_child(key,name,directory,source,env,fds,testing):
    source.seek(0)
    subprocess.run([sys.executable, '-B', '-s', str(Path(__file__).resolve()), 'invoke', rpc.PLUGINS[key], name, directory],
                   stdin=source, stdout=subprocess.DEVNULL, stderr=None if testing else subprocess.DEVNULL, env=env,
                   pass_fds=fds, check=True, timeout=rpc.TIMEOUT)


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
                if obj['name'] in (HAPPY, OMNI):
                    with reserve_receipt(uid, obj['prompt'], obj['node'], jobs.key) as fd:
                        try:
                            execute(jobs.key, obj['name'], directory, source, target, fd, (uid, obj['prompt'], obj['node']))
                        finally:
                            state = 'saved' if saved_receipt(fd, obj['name']) else 'unconfirmed'
                            print('receipt', obj['prompt'], obj['node'], state, flush=True)
                else:
                    execute(jobs.key, obj['name'], directory, source, target, None, (uid, obj['prompt'], obj['node']))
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
            if os.getenv('AM114_ACCEPTANCE') == '1' and not isinstance(exc, rpc.faults.Failure):
                raise
            sys.exit(rpc.faults.CODES[rpc.faults.classify(exc)][0])
    else:
        main(sys.argv[1])
