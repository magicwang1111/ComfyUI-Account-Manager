"""Route ComfyUI's file helpers by trusted request and queued prompt identity."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
if __package__:
    from . import native_media
else:
    import native_media
import re


_workspace = ContextVar('am_workspace', default=None)
_KEY = '_am_workspace'
_KINDS = ('input', 'output', 'temp')


class _Binding(str):
    """Only the queue creates this value. JSON extra_data cannot supply one."""


class _Run(str):
    """Private job directory. Only a kernel-authenticated dispatcher can issue one."""


def run_binding(token):
    if type(token) is not str or not re.fullmatch('[0-9a-f]{32}', token):
        raise ValueError('Invalid job directory')
    return {_KEY: _Run(token)}


@contextmanager
def context(token):
    if type(token) not in (str, _Run) or not re.fullmatch('[0-9a-f]{32}', token):
        raise ValueError('Invalid workspace')
    previous = _workspace.set(token)
    try:
        yield
    finally:
        _workspace.reset(previous)


def active():
    return _workspace.get()


def current():
    token = _workspace.get()
    if token is None:
        raise PermissionError('Missing workspace')
    return token


def _execution(extra_data):
    data = dict(extra_data or {})
    binding = data.pop(_KEY, None)
    if binding is None:
        # PromptExecutor.execute calls execute_async inside its context.
        return current(), data
    if type(binding) is _Run:
        return binding, data
    if type(binding) is not _Binding:
        raise PermissionError('Untrusted workspace')
    return str(binding), data


def check_run_path(root, token, path):
    # File-oriented plugins can use Python I/O directly instead of folder_paths.
    # An executing node may only see the job copy of account data.
    import os
    if not isinstance(path, (str, bytes, os.PathLike)):
        return
    target = Path(os.fsdecode(path)).resolve()
    if target.is_relative_to(root / 'executions' / token):
        return
    if (target.is_relative_to(root) or target.is_relative_to(Path('/home/ubuntu/work/ComfyUI').absolute())
            or target.is_relative_to(Path('/etc/am114-native').absolute()) or target.is_relative_to(Path('/proc').absolute())):
        raise PermissionError('Foreign workspace path')


def install(server, state: Path):
    import folder_paths
    from execution import MAXIMUM_HISTORY_SIZE, PromptExecutor

    root = state.resolve(strict=True)

    if native_media.enabled() or root.name.startswith('am114-pool-test-'):
        import sys
        def audit(event, args):
            if event in ('open', 'os.scandir', 'os.listdir', 'os.remove', 'os.rename', 'os.mkdir', 'os.rmdir'):
                token = active()
                if type(token) is _Run:
                    check_run_path(root, token, args[0])
                    if event == 'os.rename':
                        check_run_path(root, token, args[1])
        sys.addaudithook(audit)

    def directory(kind):
        token = current()
        if native_media.enabled() and type(token) is not _Run:
            return str(native_media.Account(token) / kind)
        path = root
        area = 'executions' if type(token) is _Run else 'workspaces'
        for part in (area, token, kind):
            path /= part
            if not path.exists():
                path.mkdir(mode=0o700, exist_ok=True)
            if path.is_symlink() or not path.is_dir() or path.resolve(strict=True) != path:
                raise PermissionError('Invalid workspace directory')
        return str(path)

    # annotated_filepath, exists_annotated_filepath, get_directory_by_type and
    # get_input_subfolders all resolve these globals at call time.
    folder_paths.get_input_directory = lambda: directory('input')
    folder_paths.get_output_directory = lambda: directory('output')
    folder_paths.get_temp_directory = lambda: directory('temp')
    annotated = folder_paths.get_annotated_filepath
    save = folder_paths.get_save_image_path

    def check_directory(path, kinds):
        resolved = Path(path).resolve()
        if not any(resolved.is_relative_to(directory(kind)) for kind in kinds):
            raise PermissionError('Foreign workspace directory')

    @wraps(annotated)
    def get_annotated_filepath(name, default_dir=None):
        if default_dir is not None:
            check_directory(default_dir, _KINDS)
        path = annotated(name, default_dir)
        check_directory(path, _KINDS)
        return path

    @wraps(save)
    def get_save_image_path(filename_prefix, output_dir, image_width=0, image_height=0):
        check_directory(output_dir, ('output', 'temp'))
        return save(filename_prefix, output_dir, image_width, image_height)

    folder_paths.get_annotated_filepath = get_annotated_filepath
    folder_paths.get_save_image_path = get_save_image_path

    _install_queue(server.prompt_queue, MAXIMUM_HISTORY_SIZE)
    if native_media.enabled():
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(state/'pending.sqlite3')) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS media_history(job TEXT PRIMARY KEY,token TEXT,record TEXT)')
            native_media.restore(server.prompt_queue, _owners, db.execute(
                'SELECT job,token,record FROM media_history ORDER BY rowid DESC LIMIT ?',
                (MAXIMUM_HISTORY_SIZE,)).fetchall()[::-1])
    execute = PromptExecutor.execute
    execute_async = PromptExecutor.execute_async

    @wraps(execute)
    def run(self, prompt, prompt_id, extra_data=None, execute_outputs=None):
        token, data = _execution(extra_data)
        with context(token):
            return execute(self, prompt, prompt_id, data, execute_outputs or [])

    @wraps(execute_async)
    async def run_async(self, prompt, prompt_id, extra_data=None, execute_outputs=None):
        token, data = _execution(extra_data)
        with context(token):
            return await execute_async(self, prompt, prompt_id, data, execute_outputs or [])

    PromptExecutor.execute = run
    PromptExecutor.execute_async = run_async


_owners = {}


def owner(prompt_id):
    return _owners.get(prompt_id) if isinstance(prompt_id, str) else None


def _install_queue(queue, limit):
    global _owners
    _owners = {}
    put = queue.put
    volatile = queue.get_current_queue_volatile
    copied = queue.get_current_queue
    history = queue.get_history
    queue.global_tasks_remaining = queue.get_tasks_remaining

    @wraps(put)
    def enqueue(item):
        # main.run_prompt merges sensitive fields into a fresh copy of extra_data
        # and removes slot 5 before recording history. Never trust user metadata.
        token = current()
        data = item[3].copy()
        data.pop(_KEY, None)
        sensitive = {**item[5], _KEY: _Binding(token)}
        if data.get('client_id'):
            sid = data['client_id']
            if not isinstance(sid, str) or not sid.startswith(token + '_'):
                raise PermissionError('Foreign client ID')
            sensitive['client_id'] = sid
            data['client_id'] = sid[33:]
        with queue.mutex:
            if len(_owners) >= limit + 128:
                live = set(queue.history)
                for group in volatile():
                    live.update(entry[1] for entry in group)
                for stale in _owners.keys() - live:
                    del _owners[stale]
            if item[1] in _owners or item[1] in queue.history:
                raise ValueError('Duplicate prompt ID')
            _owners[item[1]] = token
            return put((*item[:3], data, item[4], sensitive, *item[6:]))

    def visible(items):
        token = _workspace.get()
        if token is None:
            return items
        return tuple([item for item in group if owner(item[1]) == token] for group in items)

    def remaining():
        if _workspace.get() is None:
            return queue.global_tasks_remaining()
        return sum(map(len, visible(volatile())))

    @wraps(history)
    def get_history(prompt_id=None, max_items=None, offset=-1, map_function=None):
        token = _workspace.get()
        if token is None:
            return history(prompt_id, max_items, offset, map_function)
        with queue.mutex:
            if prompt_id is not None:
                if owner(prompt_id) != token:
                    return {}
                return history(prompt_id=prompt_id, map_function=map_function)
            ids = [key for key in queue.history if owner(key) == token]
            if offset < 0:
                offset = max(0, len(ids) - max_items) if max_items is not None else 0
            if max_items is not None:
                ids = ids[offset:offset + max(0, max_items)]
            else:
                ids = ids[offset:]
            return {key: map_function(queue.history[key]) if map_function else queue.history[key] for key in ids}

    queue.put = enqueue
    queue.get_current_queue_volatile = lambda: visible(volatile())
    queue.get_current_queue = lambda: visible(copied())
    queue.get_tasks_remaining = remaining
    queue.get_history = get_history
