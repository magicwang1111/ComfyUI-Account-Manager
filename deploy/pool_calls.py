"""Private continuations for 114. No provider socket is held by a ComfyUI execution thread.

An attempt is unique per (account workspace, prompt, node, list index, occurrence). The dispatcher sees
only the round and claim. Opaque requests, replies and local node checkpoints
never enter the scheduler, public input directories or published history.
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile

if __package__:
    from . import provider_client as rpc
else:
    import provider_client as rpc

require = rpc.wire.require
NODE = re.compile(r'[a-zA-Z0-9_-]{1,64}(?::[a-zA-Z0-9_-]{1,64}){0,12}')
MAX_CALLS = 512  # Match the provider receipt store.
MAPPED = re.compile(r'm:([a-f0-9]{64}):([0-9]+):([0-9]+)')


def call_id(node, index, occurrence):
    # Re-execution after a lease change starts at the same per-index ordinal.
    if not index and not occurrence and not MAPPED.fullmatch(node) and len(node) <= 160 and NODE.fullmatch(node):
        return node
    return f'm:{hashlib.sha256(node.encode()).hexdigest()}:{index}:{occurrence}'


def persist(path, data):
    raw = json.dumps(data, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
    require(len(raw) <= 31 << 20)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(stream.name, path)
    sync_directory(path.parent)


def sync_directory(path):
    if os.name == 'posix':
        fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def directory(path):
    path.mkdir(mode=0o700, exist_ok=True)
    require(path.resolve(strict=True) == path and path.is_dir())
    return path


def key(node):
    require(type(node) is str and len(node) <= 160 and NODE.fullmatch(node))
    return hashlib.sha256(node.encode()).hexdigest()


def checked(path):
    require(path.resolve(strict=True) == path and path.is_file() and path.stat().st_nlink == 1
            and 0 < path.stat().st_size <= rpc.wire.MAX_BYTES)
    return path


def validate_calls(calls, graph):
    require(type(calls) is dict and len(calls) <= MAX_CALLS)
    owners = None
    for node, name in calls.items():
        key(node)
        mapped = MAPPED.fullmatch(node)
        if mapped:
            if owners is None:
                owners = {hashlib.sha256(k.encode()).hexdigest(): k for k in graph}
            source = owners.get(mapped[1])
            require(source is not None and call_id(source, int(mapped[2]), int(mapped[3])) == node)
        else:
            source = node
        require(name in rpc.REMOTE and graph.get(source, {}).get('class_type') == name)


class Plan:
    """One execution lease. Paid results are replayed by ID even across different PIDs."""
    def __init__(self, job, root, graph, previous=None):
        self.job, self.root, self.graph = job, root, graph
        self.files = directory(root/'private')
        self.prior = previous or {'round': 0, 'calls': {}, 'errors': {}, 'cache': []}
        self.calls = self.prior['calls']
        self.errors = self.prior['errors']
        self.cache = set(self.prior['cache'])
        self.pending = {}
        self.failures = {}
        self.new_cache = set()
        validate_calls(self.calls, graph)
        require(self.errors.keys() <= self.calls.keys() and self.cache <= graph.keys())
        for node in self.calls.keys() - self.errors.keys():
            checked(self.files/(key(node)+'.ret'))
        for node in self.cache:
            checked(self.files/(key(node)+'.memo'))

    def remember(self, node, name, code, detail=None):
        mapped = MAPPED.fullmatch(node)
        source = next(k for k in self.graph if hashlib.sha256(k.encode()).hexdigest()==mapped[1]) if mapped else node
        self.failures[source] = (name, code, detail or {})

    def project_error(self, data):
        # Only trust a failure recorded by this invocation, never text supplied by a plugin.
        entry = self.failures.get(str(data.get('node_id')))
        if entry and entry[0] == data.get('node_type'):
            name, code, details = entry
            data['exception_message'] = rpc.faults.public_message(code, details)
            data['am114_details'] = details
            return code

    def invoke(self, job, node, name, params, *, roots, media_dir):
        require(job == self.job and node not in self.pending)
        validate_calls({node: name}, self.graph)
        if node in self.calls:
            require(self.calls[node] == name)
            if node in self.errors:
                code = rpc.faults.checked(self.errors[node])
                # A legacy unknown from a parked call never proves non-submission.
                self.remember(node, name, 'unconfirmed' if code=='unknown' or code in rpc.faults.LOCAL else code)
                raise RuntimeError(rpc.faults.public_message(code))
            with checked(self.files/(key(node)+'.ret')).open('rb') as src:
                try:
                    return rpc.wire.load(src, media_dir=media_dir)
                except Exception:
                    self.remember(node, name, 'received')
                    raise RuntimeError(rpc.faults.public_message('received')) from None
        require(len(self.calls) + len(self.pending) < MAX_CALLS)
        request = self.files/(key(node)+'.req')
        durations = {}
        try:
            with request.open('xb') as dst:
                rpc.wire.dump(params, dst, roots=roots, durations=durations, request=True)
        except rpc.wire.TensorLimit as exc:
            request.unlink(missing_ok=True)
            self.remember(node, name, 'tensorlimit', exc.details)
            raise RuntimeError(rpc.faults.public_message('tensorlimit', exc.details)) from None
        except Exception:
            self.remember(node, name, 'localmedia')
            raise RuntimeError(rpc.faults.public_message('media')) from None
        issue = rpc.faults.preflight(name, params, durations)
        if issue:
            request.unlink()
            code, detail = issue
            self.remember(node, name, code, detail)
            raise RuntimeError(rpc.faults.public_message(code, detail))
        self.pending[node] = name
        return None

    def stage(self, claim):
        require(self.pending)
        return dict(job=self.job, claim=claim, previous=self.prior['round'], calls=self.pending,
                    cache=sorted(self.new_cache))


def deliver(root, job, node, name):
    """The durable intent is written *before* the first possibly billable byte.

    A restart can reuse an atomically published reply. An ambiguous result is
    terminal for this attempt. Never reconnect in an attempt to recover it.
    """
    stem = root/'private'/key(node)
    reply = stem.with_suffix('.ret')
    outcome = stem.with_suffix('.err')
    sent = stem.with_suffix('.sent')
    source = stem.with_suffix('.req')
    if reply.exists() or outcome.exists():
        return
    if sent.exists():
        persist(outcome, 'unknown')
        return
    received = False
    temporary = stem.with_suffix('.part')
    try:
        with checked(source).open('rb') as src, temporary.open('wb') as dst:
            with sent.open('xb') as marker:
                marker.write(b'1')
                marker.flush()
                os.fsync(marker.fileno())
            sync_directory(sent.parent)
            rpc.exchange(job, node, name, src, dst)
            received = True
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(temporary, reply)
        sync_directory(reply.parent)
    except Exception as exc:
        if not reply.exists():
            persist(outcome, 'persist' if received else rpc.faults.classify(exc))
    finally:
        temporary.unlink(missing_ok=True)
    source.unlink(missing_ok=True)


class Ledger:
    """One per home. ComfyUI and its HTTP server remain free while the supplier polls."""
    def __init__(self, state):
        self.base = directory(state/'continuations')
        self.active = {}
        self.io = ThreadPoolExecutor(max_workers=8, thread_name_prefix='provider-io')

    def path(self, job):
        require(re.fullmatch('[a-f0-9-]{36}', job))
        root = self.base/job.replace('-', '')
        require(root.parent == self.base and root.resolve() == root)
        return root

    def create(self, job):
        root = directory(self.path(job))
        for kind in ('private', 'output', 'temp'):
            directory(root/kind)
        return root

    def load(self, job):
        path = self.path(job)/'state.json'
        if path.exists():
            result = json.loads(path.read_bytes())
            require(result['job'] == job)
            return result

    def stage(self, job, claim, graph, record):
        root = self.path(job)
        require(record['job'] == job and record['claim'] == claim and re.fullmatch('[0-9a-f]{32}', claim))
        previous = self.load(job) or dict(round=0, calls={}, cache=[], errors={}, claim=None, ready=True)
        if previous['claim'] == claim:
            return previous['round']
        require(previous['ready'] and previous['round'] == record['previous'] and job not in self.active)
        pending = record['calls']
        require(pending and previous['calls'].keys().isdisjoint(pending))
        calls = {**previous['calls'], **pending}
        validate_calls(calls, graph)
        for node in pending:
            checked(root/'private'/(key(node)+'.req'))
        cache = set(record['cache'])
        require(cache <= graph.keys() and cache.isdisjoint(previous['cache']))
        for node in cache:
            checked(root/'private'/(key(node)+'.memo'))
        state = dict(job=job, claim=claim, round=previous['round']+1, pending=list(pending), ready=False,
                     calls=calls, cache=previous['cache']+sorted(cache), errors=previous['errors'])
        routes = rpc.dispatch_routes(graph, pending)
        if routes:
            state['routes'] = routes
        persist(root/'state.json', state)
        return state['round']

    async def run(self, job, state):
        root = self.path(job)
        loop = asyncio.get_running_loop()
        # Keep this work separate from asyncio's shared executor used by the
        # gateway for transfers. Each supplier also enforces its own quota.
        results = await asyncio.gather(*(loop.run_in_executor(self.io, deliver,
            root, job, node, state.get('routes', {}).get(node, state['calls'][node])) for node in state['pending']), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        for node in state['pending']:
            error = root/'private'/(key(node)+'.err')
            if error.exists():
                state['errors'][node] = rpc.faults.checked(json.loads(error.read_bytes()))
            else:
                checked(root/'private'/(key(node)+'.ret'))
        state.update(ready=True, pending=[])
        persist(root/'state.json', state)

    def advance(self, job, claim):
        state = self.load(job)
        require(state and state['claim'] == claim)
        task = self.active.get(job)
        if task and task.done():
            self.active.pop(job)
            task.result()
            task = None
        if not task and not state['ready']:
            self.active[job] = asyncio.create_task(self.run(job, state))
        return dict(ready=state['ready'], round=state['round'])

    def export(self, job, generation):
        state = self.load(job)
        if not generation:
            require(state is None)
            return None, []
        require(state and state['round'] == generation and state['ready'])
        replay = {k: state[k] for k in ('round','calls','cache','errors')}
        files = [('private', key(node)+'.ret') for node in state['calls'].keys()-state['errors'].keys()]
        files.extend(('private', key(node)+'.memo') for node in state['cache'])
        return replay, files

    def discard(self, job):
        require(job not in self.active)
        root = self.path(job)
        if root.exists():
            shutil.rmtree(root)
