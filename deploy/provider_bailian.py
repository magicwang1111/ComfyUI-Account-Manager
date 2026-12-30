"""Resolve only the operator-configured Model Studio origin, never workflow input."""
import json
import re

DEFAULT = 'dashscope.aliyuncs.com'


def host(base):
    base = str(base or DEFAULT).strip().rstrip('/')
    for path in ('/compatible-mode/v1', '/api/v1'):
        if base.endswith(path):
            base = base[:-len(path)]
            break
    name = base.lower().removeprefix('https://')
    if len(name.rstrip('.')) > 253 or not re.fullmatch(
            r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,62}\.?', name):
        raise ValueError('Invalid Model Studio origin')
    return name


def configured(credential, key):
    data = json.loads(credential.read_text(encoding='utf-8-sig'))
    return host(data.get(key))
