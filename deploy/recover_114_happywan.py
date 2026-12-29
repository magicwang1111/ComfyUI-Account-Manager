"""Operator-only GET of a previously accepted HappyWan job. Run via the matching shell script."""
import asyncio
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

import httpx

if __package__:
    from . import provider_runtime as runtime, provider_service as service, provider_video as video
else:
    import provider_runtime as runtime
    import provider_service as service
    import provider_video as video

require = service.require
RECEIPTS = Path('/var/lib/am114-providers-wan')
RESULTS = Path('/var/lib/am114-recovered-wan')


def accepted(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == 37)
        require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o600)
        value = stream.read(38).decode('ascii')
    require(value.endswith('\n') and service.WAN_ID.fullmatch(value[:-1]))
    return value[:-1]


def describe(client, name, task):
    require(service.WAN_ID.fullmatch(task))
    request = client.build_request('GET', f'https://{name}/api/v1/tasks/{task}')
    runtime.target(runtime.WAN, request, dash=name)
    response = client.send(request, follow_redirects=False)
    require(response.status_code == 200)
    out = response.json()['output']
    require(out['task_id'] == task)
    status = out['task_status']
    require(status in ('PENDING', 'RUNNING', 'SUCCEEDED', 'FAILED', 'CANCELED', 'CANCELLED'))
    print('wan_status', status, flush=True)
    return out


async def fetch(out, path):
    require(out['task_status'] == 'SUCCEEDED' and not path.exists() and not path.is_symlink())
    hosts = video.approved_hosts(service.HAPPY)
    video.result_host(out['video_url'], hosts)
    # Same filesystem. A failure or an occupied target never replaces a previous recovery.
    with tempfile.TemporaryDirectory(dir=path.parent) as root:
        local = await video.download_result(out['video_url'], Path(root), hosts)
        with open(local, 'r+b') as stream:
            os.fsync(stream.fileno())
        os.link(local, path, follow_symlinks=False)
    print('recovered_bytes', path.stat().st_size, flush=True)


def main(uid, prompt, node, action):
    require(os.geteuid() != 0 and not os.getenv('AM114_ACCEPTANCE'))
    require(action in ('status', 'download') and uid in os.environ['AM114_WORKERS'].split(','))
    require(RECEIPTS.resolve(strict=True) == RECEIPTS and os.statvfs(RECEIPTS).f_flag & os.ST_RDONLY)
    receipt = service.receipt_path(RECEIPTS, int(uid), prompt, node)
    task = accepted(receipt)
    source = Path(os.environ['CREDENTIALS_DIRECTORY']) / 'config.local.json'
    name = runtime.model_studio_host(runtime.WAN, source)
    key = json.loads(source.read_text('utf-8-sig'))['bailian_api_key'].strip()
    sys.addaudithook(service.network_policy)
    with httpx.Client(headers={'Authorization':'Bearer '+key}, trust_env=False, timeout=15) as client:
        out = describe(client, name, task)
    if action == 'download':
        require(Path(os.environ['STATE_DIRECTORY']) == RESULTS and RESULTS.resolve(strict=True) == RESULTS)
        info = RESULTS.stat()
        require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700)
        asyncio.run(fetch(out, RESULTS / receipt.with_suffix('.mp4').name))


if __name__ == '__main__':
    try:
        main(*sys.argv[1:])
    except Exception as exc:
        print('recovery_stopped', type(exc).__name__, flush=True)
        sys.exit(1)
