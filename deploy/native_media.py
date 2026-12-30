"""Account-scoped media under the original ComfyUI roots, outside execution scratch."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re

CST = timezone(timedelta(hours=8))
BASE = Path('/home/ubuntu/work/ComfyUI')


def enabled():
    return bool(os.environ.get('AM114_NATIVE_ACCOUNTS'))


def slug(token):
    registry = Path(os.environ['AM114_NATIVE_ACCOUNTS'])
    name = json.loads(registry.read_bytes()).get(token)
    if not isinstance(name, str) or not re.fullmatch(r'[\w-]{1,80}', name):
        raise PermissionError('Unknown media account')
    return name


def day(timestamp):
    return datetime.fromtimestamp(timestamp, CST).date().isoformat()


class Account:
    def __init__(self, token):
        self.name = slug(token)
        self.temp = BASE / 'temp' / os.environ['AM114_NATIVE_PORT'] / 'temp'

    def __truediv__(self, kind):
        path = {'input': BASE/'input'/self.name, 'output': BASE/'output', 'temp': self.temp/self.name}[kind]
        if path.resolve(strict=True) != path or not path.is_dir():
            raise PermissionError('Invalid media root')
        return path

    def prefix(self, date, job):
        return [date, self.name, job]

    def authorize_output(self, folder):
        parts = folder.split('/')
        if (len(parts) < 3 or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', parts[0])
                or parts[1] != self.name or not re.fullmatch('[0-9a-f]{32}', parts[2])):
            raise PermissionError('Foreign output')


def restore(queue, owners, rows):
    for job, token, raw in rows:
        record = json.loads(raw)
        if (record['prompt'][1] != job or len(record['prompt']) != 5 or job in owners
                or not re.fullmatch('[0-9a-f]{32}', token)):
            raise ValueError('Invalid history binding')
        owners[job] = token
        queue.history[job] = record
