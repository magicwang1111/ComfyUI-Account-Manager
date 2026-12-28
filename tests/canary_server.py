"""Single-worker canary. Run only in a fresh systemd private network/runtime directory."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import ssl
import subprocess
import sys
import time
from urllib.parse import quote

from aiohttp import web, ClientSession, DummyCookieJar


async def main():
    stage = Path(__file__).resolve().parent
    base = Path.cwd()
    if (os.getuid() == 0 or not base.name.startswith('amgray-') or base.parent != Path('/run')
            or set(os.listdir('/sys/class/net')) != {'lo'}):
        raise RuntimeError('requires private network and transient user')
    os.umask(0o077)
    # ResourceGate and checkpoints both need a real disk. PrivateTmp is isolated and disk-backed.
    core = Path('/tmp') / base.name
    shutil.copytree(stage / 'core', core)
    plugin = core / 'custom_nodes/ComfyUI-Account-Manager'
    shutil.copy(Path(os.environ['CREDENTIALS_DIRECTORY'])/'test-users.json', plugin/'users_db.json')
    config = json.loads((plugin/'config.json').read_text())
    assert config['users_db'] == 'users_db.json' and not config.get('cloud_archive_enabled')
    sys.path.insert(0, str(plugin))
    from monitor.security import Store
    from monitor.security.admin import write_policy
    store = Store(plugin/'users_db.json')
    store.provision()
    with store.db(True) as db:
        write_policy(db, '', dict(allow=['127.0.0.1'], proxies=['127.0.0.1'], mtls_proxies=['127.0.0.1'],
                                  programmatic_api_enabled=True))
        write_policy(db, 'gray-user', dict(program='--applications-only' not in sys.argv, allow=['127.0.0.1']))
    subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','1','-subj','/CN=localhost',
                    '-addext','subjectAltName=IP:127.0.0.1','-keyout','tls.key','-out','tls.pem'], check=True, stderr=subprocess.DEVNULL)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain('tls.pem','tls.key')
    ctx.load_verify_locations(stage/'client.pem')
    ctx.verify_mode = ssl.CERT_OPTIONAL
    child = subprocess.Popen([sys.executable, 'main.py','--listen','127.0.0.1','--port','8187','--cpu',
                              '--disable-auto-launch','--disable-metadata','--offline'],cwd=core,
                             stdout=open('worker.log','wb'),stderr=subprocess.STDOUT)
    for _ in range(900):
        if child.poll() is not None:
            print('worker stopped',flush=True)
            await asyncio.sleep(300)
            raise RuntimeError('worker stopped')
        try:
            _, writer = await asyncio.open_connection('127.0.0.1',8187)
            writer.close()
            break
        except OSError:
            await asyncio.sleep(1)
    else:
        raise TimeoutError('worker startup')
    with sqlite3.connect(plugin/'port_leases.sqlite3') as db:
        # One private CPU worker; no nested systemd service or spare production workers.
        settings = dict(prompt_enabled=1,workers=0,isolate=0)
        if '--applications-only' in sys.argv:
            # Match 220's recovery windows for the read-only test. Preserve all pressure thresholds.
            settings.update(recover=2, short_recover=1, prompt_enabled=0)
        db.execute("INSERT OR REPLACE INTO direct_settings VALUES('',?)", (json.dumps(settings),))
    monitor = subprocess.Popen(['/mnt/Comfyui-admin/monitor/venv/bin/python','-m','monitor',
        '--scheduler','scheduler.sqlite3','--users','users_db.json','--database',str(base/'monitor.sqlite3'),
        '--ports','8187','--public-origin','https://127.0.0.1:28191'],cwd=plugin,
        stdout=open('monitor.log','wb'),stderr=subprocess.STDOUT)
    # Mirror SharedSampler's key for this isolated database only, never the production gate.
    key = hashlib.sha256(os.fsencode((plugin/'port_leases.sqlite3').resolve())).hexdigest()[:24]
    snapshot = Path('/dev/shm') / f'am-pressure-{os.geteuid()}-{key}' / 'sample.json'

    async def readiness(request):
        try:
            data = json.loads(snapshot.read_bytes())
            ready = (data['pid'] == child.pid and data['metrics'] and not data['blocked']
                     and not data['io'] and 0 <= time.time() - snapshot.stat().st_mtime < 4)
        except FileNotFoundError:
            ready = False
        return web.json_response({'ready': bool(ready)})

    async with ClientSession(cookie_jar=DummyCookieJar(), auto_decompress=False, trust_env=False) as client:
        async def proxy(request):
            port = request.app['target']
            headers = {k:v for k,v in request.headers.items() if k.lower() in
                       ('host','content-type','authorization','origin','cookie','user-agent','accept','range')}
            headers.update({'X-Forwarded-For':'127.0.0.1','X-Forwarded-Proto':'https','Accept-Encoding':'identity'})
            cert = request.transport.get_extra_info('ssl_object').getpeercert(binary_form=True)
            if cert:
                headers.update({'X-AM-Client-Verify':'SUCCESS', 'X-AM-Client-Cert':quote(ssl.DER_cert_to_PEM_cert(cert), safe='')})
            async with client.request(request.method, f'http://127.0.0.1:{port}{request.rel_url}',
                                      headers=headers, data=await request.read(), allow_redirects=False) as r:
                response = web.Response(status=r.status,body=await r.read())
                for k,v in r.headers.items():
                    if k.lower() in ('content-type','cache-control','location','retry-after','set-cookie'):
                        response.headers.add(k,v)
                return response
        runners = []
        for port in (8187,8191):
            app = web.Application(client_max_size=16*1024**2)
            app['target'] = port
            if port == 8187:
                app.router.add_get('/_canary/ready', readiness)
            app.router.add_route('*','/{path:.*}',proxy)
            runner = web.AppRunner(app,access_log=None)
            await runner.setup()
            await web.UnixSite(runner, str(base/f'{port}.sock'),ssl_context=ctx).start()
            runners.append(runner)
        print('canary ready',flush=True)
        while child.poll() is None and monitor.poll() is None:
            await asyncio.sleep(2)
        raise RuntimeError('canary process exited')


if __name__ == '__main__':
    asyncio.run(main())
