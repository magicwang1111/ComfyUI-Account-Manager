"""Read-only Model Studio preflight. Never upload user content or submit a task."""
import os
from pathlib import Path
import socket
import ssl
import sys
import time
import json
import httpx
if __package__:
    from . import provider_runtime as runtime, provider_service as service
else:
    import provider_runtime as runtime
    import provider_service as service


def happywan_match(result, start):
    """Match one recent task by time only. This does not establish ownership."""
    from datetime import datetime, timedelta
    import re
    tasks = result.get('data', result.get('tasks'))
    if not isinstance(tasks, list) or not tasks or len(tasks) > 10:
        return None
    matches, stamps = [], []
    for row in tasks:
        stamp = row.get('gmt_create')
        if (row.get('model_name') != 'happywan' or type(stamp) is not int or
                not re.fullmatch('[a-zA-Z0-9_-]{1,160}', str(row.get('task_id') or ''))):
            return None
        stamps.append(stamp)
        created = datetime.fromtimestamp(stamp / 1000, tz=start.tzinfo)
        if start <= created < start + timedelta(seconds=90):
            status = row.get('status')
            if status not in ('RUNNING', 'PENDING', 'SUCCEEDED', 'FAILED', 'CANCELED', 'CANCELLED'):
                status = 'UNKNOWN'
            matches.append((created.isoformat(), status))
    if result.get('total_page') != 1:
        if stamps != sorted(stamps, reverse=True) or stamps[-1] >= start.timestamp() * 1000:
            return None
    return matches[0] if len(matches) == 1 else None


def happywan_window(source, name, since):
    """Read-only status for a 90-second window. No ID, input, or result URL is logged."""
    from datetime import datetime, timedelta, timezone
    china = timezone(timedelta(hours=8))
    start = datetime.strptime(since, '%Y-%m-%dT%H:%M:%S').replace(tzinfo=china)
    args = dict(model_name='happywan', page_no=1, page_size=10)
    data = json.loads(source.read_text(encoding='utf-8-sig'))
    with httpx.Client(timeout=15, trust_env=False, follow_redirects=False) as client:
        reply = client.get('https://'+name+'/api/v1/tasks', params=args,
                           headers={'Authorization':'Bearer '+data['bailian_api_key'].strip()})
    print('task_list', reply.status_code, flush=True)
    if reply.status_code != 200:
        return 1
    body = reply.json()
    match = happywan_match(body.get('output', body), start)
    if match:
        print('single_task', *match, flush=True)
        return 0
    print('task_status_unconfirmed', flush=True)
    return 1


def probe(key):
    assert key in ('llm', 'wan') and os.geteuid() and not os.getenv('AM114_ACCEPTANCE')
    source=Path(os.environ['CREDENTIALS_DIRECTORY'])/'config.local.json'
    field='BAILIAN_BASE_URL' if key=='llm' else 'bailian_base_url'
    name=runtime.provider_bailian.configured(source,field)
    sys.addaudithook(service.network_policy)
    if key == 'wan' and len(sys.argv) == 4 and sys.argv[2] == '--happywan-window':
        return happywan_window(source, name, sys.argv[3])
    for label,host in [('model',name)]+([('storage',runtime.oss_host(source))] if key=='wan' else []):
        start=time.time()
        try:
            results=socket.getaddrinfo(host,443,socket.AF_INET,socket.SOCK_STREAM)
            print(label,'dns=yes',round(time.time()-start,2),flush=True)
            import certifi
            context=ssl.create_default_context(cafile=certifi.where())
            print('trust',len(ssl.create_default_context().get_ca_certs()),len(context.get_ca_certs()),flush=True)
            with socket.create_connection((results[0][4][0],443),timeout=8) as conn:
                with context.wrap_socket(conn,server_hostname=host) as secure:
                    print(label,'tls=yes',secure.version(),flush=True)
        except Exception as exc:
            print(label,'failed',type(exc).__name__,getattr(exc,'verify_code',None),round(time.time()-start,2),flush=True)
            if label=='model': return 1
    if key=='llm' and '--catalog' in sys.argv:
        config=json.loads(source.read_text(encoding='utf-8-sig'))
        with httpx.Client(timeout=10, trust_env=False, follow_redirects=False) as client:
            response=client.get('https://'+name+'/compatible-mode/v1/models',headers={'Authorization':'Bearer '+config['BAILIAN_API_KEY'].strip()})
            print('model_catalog',response.status_code,flush=True)
            if response.status_code==200:
                rows={x.get('id') for x in response.json()['data']}
                print('listed_max', 'qwen4-max' in rows, 'listed_omni', 'qwen3.8-omni-flash' in rows,flush=True)
    if key=='llm' and '--upload-check' in sys.argv:
        import asyncio
        from urllib.parse import urlsplit
        config=json.loads(source.read_text(encoding='utf-8-sig'))
        async def check():
            runtime.guard_http(runtime.LLM, dash=name)
            async with httpx.AsyncClient(base_url='https://'+name,timeout=10,trust_env=False) as client:
                reply=await client.get('/api/v1/uploads',params={'action':'getPolicy','model':'qwen3.8-omni-flash'},
                    headers={'Authorization':'Bearer '+config['BAILIAN_API_KEY'].strip()})
                print('upload_policy',reply.status_code,flush=True)
                if reply.status_code==200:
                    url=urlsplit(reply.json()['data']['upload_host'])
                    request = client.build_request('POST',reply.json()['data']['upload_host'])
                    runtime.target(runtime.LLM,request,dash=name)
                    print('upload_route_verified',url.hostname in runtime.UPLOAD,flush=True)
        asyncio.run(check())
    return 0


if __name__=='__main__':
    try:
        sys.exit(probe(sys.argv[1]))
    except Exception as exc:
        print('offline',type(exc).__name__,flush=True)
        sys.exit(1)
