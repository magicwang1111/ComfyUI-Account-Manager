"""Owner-scoped Agent child reads without starting a ComfyUI instance."""
import hashlib
import json
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from .history_store import HistoryStore
from .scheduler_store import SchedulerStore


class _ReadOnly:
    # Opening an Agent reader must not initialize, migrate or chmod the shared databases.
    def __init__(self, path):
        self.database = Path(path).resolve(strict=True).as_uri() + '?mode=ro'

    def _connect(self):
        db = sqlite3.connect(self.database, uri=True, timeout=2)
        db.row_factory = sqlite3.Row
        return db


class ChildHistory(_ReadOnly, HistoryStore):
    pass


class ChildScheduler(_ReadOnly, SchedulerStore):
    def candidates(self, allowed, stale_seconds):
        with closing(self._connect()) as db:
            rows = db.execute('''SELECT port FROM scheduler_workers w
                WHERE last_heartbeat >= ? AND quarantine_reason IS NULL
                AND NOT EXISTS (SELECT 1 FROM scheduler_draining_workers d WHERE d.port=w.port)
                ORDER BY port''', (time.time() - stale_seconds,))
            return [row[0] for row in rows if row[0] in allowed]

    def status(self, prompt_id, owner):
        with closing(self._connect()) as db:
            row = db.execute('SELECT status FROM scheduler_jobs WHERE prompt_id=? AND owner_id=?',
                             (prompt_id, owner)).fetchone()
            return row[0] if row else None


class AgentChildren:
    def __init__(self, routes, scheduler, history, output):
        self.routes = routes
        self.scheduler = ChildScheduler(scheduler)
        self.history = ChildHistory(history)
        self.output = Path(output).resolve()

    def authorize(self, token):
        claims = self.routes.sessions.jwt_auth.decode_access_token(token)
        task = self.routes.store.get(claims['am_agent'])
        if (not task or task['owner'] != claims['id'] or not task['lease']
                or task['lease'] != claims.get('am_lease') or task['lease_until'] <= time.time()
                or task['state'] not in ('running', 'delivering')):
            raise PermissionError('Inactive Agent lease')
        return task

    def result(self, task, prompt_id):
        if not any(c['prompt_id'] == prompt_id for c in self.routes.store.children(task['id'])):
            raise PermissionError('Unrelated child')
        data = self.history.query(owner_id=task['owner'], prompt_id=prompt_id)
        if not data:
            state = self.scheduler.status(prompt_id, task['owner'])
            if state in ('failed', 'worker_lost', 'cancelled'):
                return {prompt_id: {'outputs': {}, 'status': {'completed': False, 'status_str': 'error',
                                                              'messages': [['child_status', {'state': state}]]}}}
        return data

    def receipt(self, task, payload):
        key = str(payload.get('client_id') or '')
        if not key or not isinstance(payload.get('prompt'), dict):
            raise ValueError('Missing child submission key or workflow')
        for child in self.routes.store.children(task['id']):
            if child['request_key'] != key:
                continue
            fingerprint = hashlib.sha256(json.dumps(payload['prompt'], sort_keys=True).encode()).hexdigest()
            if fingerprint != child['fingerprint']:
                raise ValueError('Child submission key conflict')
            if child['response']:
                return json.loads(child['response'])
            pid = child['prompt_id']
            if self.scheduler.status(pid, task['owner']) or self.history.query(owner_id=task['owner'], prompt_id=pid):
                return {'status': 200, 'body': {'prompt_id': pid}}
            # The ingress has reserved an ID but has not confirmed enqueueing.
            return {'status': 409, 'body': {'error': 'Submission outcome unknown', 'prompt_id': pid}}
        return None

    def output_file(self, task, folder, filename):
        # Serve only plain, canonical output files from this user's own child history.
        if not filename or Path(filename).name != filename or '\\' in folder + filename:
            raise PermissionError('Invalid output name')
        path = self.output / folder / filename
        if not path.is_relative_to(self.output) or path.resolve() != path or Path(folder).is_absolute():
            raise PermissionError('Invalid output path')
        parts = path.relative_to(self.output).parts
        index = 1 if parts and re.fullmatch(r'\d{4}-\d{2}-\d{2}', parts[0]) else 0
        if len(parts) <= index + 1:
            return None
        users = self.routes.sessions.users_db.load_users()
        if [uid for uid, u in users.items() if parts[index] in (uid, u.get('username'))] != [task['owner']]:
            raise PermissionError('Unowned output')
        for child in self.routes.store.children(task['id']):
            pid = child['prompt_id']
            item = self.history.query(owner_id=task['owner'], prompt_id=pid).get(pid, {})
            for output in item.get('outputs', {}).values():
                for entries in output.values():
                    if isinstance(entries, list) and any(isinstance(x, dict) and x.get('type', 'output') == 'output'
                            and x.get('filename') == filename and x.get('subfolder', '') == folder for x in entries):
                        return path if path.is_file() else None
        raise PermissionError('Unrelated output')
