"""Exercise the isolated 220 canary via the Windows SSH forwards. Never print credential material."""
import hashlib
import json
import os
from pathlib import Path
import ssl
import sys
import time

import pyotp
import requests
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'examples'))
from comfy_api import Client, RequestRejected

WEB = 'https://127.0.0.1:28187'
ADMIN = 'https://127.0.0.1:28191'


def checked(response, expected=200):
    if response.status_code != expected:
        try:
            reason = response.json().get('error')
        except ValueError:
            reason = 'non_json'
        raise RuntimeError(f'{response.status_code} {reason if isinstance(reason, str) and len(reason)<90 else "request failed"}')
    return response.json()


def main(root, passwords, applications_only=False):
    os.environ.update(COMFY_BASE=WEB, COMFY_CLIENT_CERT=str(root/'client.pem'),
                      COMFY_CLIENT_KEY=str(root/'client.key'), REQUESTS_CA_BUNDLE=str(root/'tls.pem'),
                      NO_PROXY='127.0.0.1')
    admin, web = requests.Session(), requests.Session()
    admin.headers['Origin'] = ADMIN
    web.headers['Origin'] = WEB
    if applications_only:
        web.cert = (str(root/'client.pem'), str(root/'client.key'))
    def post(session,url,expected=200,**data):
        values = {'json':data} if session is admin else {'data':data}
        return checked(session.post(url, timeout=25,allow_redirects=False,**values), expected)
    def login(**kw):
        return post(web,WEB+'/login',202,username='test01',**kw)
    def report():
        return checked(admin.get(ADMIN+'/api/security',timeout=15))
    challenge = post(admin,ADMIN+'/api/login',202,username='grayadmin',password=passwords['gray-admin'])
    otp = pyotp.TOTP(challenge['secret'])
    step = int(time.time() // 30)
    signed = post(admin,ADMIN+'/api/login',username='grayadmin',challenge=challenge['challenge'],code=otp.at(step*30))
    assert len(signed['recovery']) == 10
    print('admin login and MFA verified',flush=True)
    def act(action,**params):
        nonlocal step
        time.sleep(max(0, (step+1)*30+1-time.time()))
        step = int(time.time()//30)
        result = post(admin,ADMIN+'/api/security',action=action,otp=otp.at(step*30),**params)
        print(action,'OK',flush=True)
        return result
    act('policy',version=report()['policies']['']['version'],changes={'strict_access':True})
    invite = act('invite',uid='gray-user')['invite']
    first = login(password=passwords['gray-user'])
    assert first['stage']=='invite'
    binding = login(challenge=first['challenge'],code=invite)
    user_otp = pyotp.TOTP(binding['secret'])
    pending = login(challenge=binding['challenge'],code=user_otp.now())
    assert pending['stage']=='pending' and 'jwt_token' not in web.cookies
    assert len(pending['recovery'])==10
    act('approve',id=pending['device'])
    verify = login(password=passwords['gray-user'])
    assert verify['stage']=='verify'
    assert post(web,WEB+'/login',username='test01',challenge=verify['challenge'],code=user_otp.now(),remember='1')['authenticated']
    assert web.get(WEB+'/',timeout=12,allow_redirects=False).status_code==200
    assert web.post(WEB+'/am/api/prompt',json={},timeout=10).status_code==403
    print('approved browser OK; web JWT denied dedicated submit',flush=True)
    fingerprint=hashlib.sha256(ssl.PEM_cert_to_DER_cert((root/'client.pem').read_text())).hexdigest()
    if applications_only:
        url = WEB + '/am/api-request'
        def staff(action, **data):
            return checked(web.post(url, json=dict(action=action, **data), timeout=15, allow_redirects=False))
        assert checked(web.get(url, timeout=10))['state'] == 'none'
        time.sleep(31 - time.time() % 30)
        request_id = staff('apply', label='Windows canary', scopes=['jobs','submit'], otp=user_otp.now())['id']
        entry = report()['api_requests'][0]
        assert entry['id'] == request_id and entry['fingerprint'] == fingerprint and entry['port'] == 8187
        assert entry['state'] == 'pending' and not report()['api_keys']
        act('api_approve_request', uid='gray-user', id=request_id, scopes=['jobs'])
        assert checked(web.get(url, timeout=10))['state'] == 'approved'
        time.sleep(31 - time.time() % 30)
        issued = staff('claim',id=request_id,otp=user_otp.now())
        assert issued['id'] == entry['key_id'] == report()['api_requests'][0]['key_id']
        assert issued['secret'].startswith('am_live_' + entry['key_id'] + '.')
        assert checked(web.get(url, timeout=10))['state'] == 'claimed'
        print('request, approval, claim and matching public key ID OK',flush=True)
    else:
        device=act('api_device',uid='gray-user',label='Windows canary',fingerprint=fingerprint)['id']
        issued=act('api_create',uid='gray-user',label='Client integration',device=device,networks=['127.0.0.1'],ports=[8187],
                   scopes=['upload','submit','jobs','history','download'])
    os.environ['COMFY_API_KEY']=issued['secret']
    api=Client()
    assert requests.get(WEB+'/api/jobs',headers=api.headers,timeout=15).status_code==403
    assert issued['secret'] not in json.dumps(report())
    print('certificate required; one-time secret verified',flush=True)
    if applications_only:
        assert admitted(api.jobs, before=wait_for_capacity)['jobs'] == []
        act('api_revoke', uid='gray-user', id=issued['id'])
        assert requests.get(WEB+'/api/jobs',headers=api.headers,cert=api.cert,timeout=15).status_code==401
        print('read-only API access and revocation OK',flush=True)
    else:
        workflow(root, admin, issued, act, api)


def wait_for_capacity():
    deadline = time.monotonic() + 480
    while time.monotonic() < deadline:
        if checked(requests.get(WEB+'/_canary/ready', timeout=5, allow_redirects=False))['ready']:
            return
        time.sleep(2)
    raise TimeoutError('isolated resource gate is still busy')


def admitted(operation, *args, before=None):
    # Only explicit resource rejections in this private, synthetic run can be retried.
    for attempt in range(3):
        if before:
            before()
        try:
            return operation(*args)
        except RequestRejected as exc:
            if (attempt == 2 or exc.status != 503 or not 0 < exc.retry_after <= 240
                    or exc.code not in ('api_disk_io_busy', 'api_recovery_pending', 'api_cpu_busy')):
                raise
            print(exc.code, 'waiting', exc.retry_after, flush=True)
            time.sleep(exc.retry_after + 1)


def workflow(root, admin, issued, act, api):
    source=root/'canary.png'
    Image.new('RGB',(320,320),(24,90,183)).save(source)
    if not (root/'input.json').exists():
        item=admitted(api.upload, source, before=wait_for_capacity)
        (root/'input.json').write_text(json.dumps(item))
        print('multipart upload OK',flush=True)
    item=json.loads((root/'input.json').read_text())
    graph={'1':dict(class_type='LoadImage',inputs={'image':'/'.join(filter(None,[item.get('subfolder'),item['name']]))}),
           '2':dict(class_type='ImageInvert',inputs={'image':['1',0]}),
           '3':dict(class_type='SaveImage',inputs={'images':['2',0],'filename_prefix':'canary'})}
    path=root/'workflow.json'
    path.write_text(json.dumps(graph))
    if not (root/'job.txt').exists():
        if api.jobs()['jobs']:
            raise RuntimeError('existing submission; check server before proceeding')
        pid=admitted(api.submit, path, before=wait_for_capacity)
        (root/'job.txt').write_text(pid)
        print('accepted',pid,flush=True)
    pid=(root/'job.txt').read_text()
    assert api.wait(pid)=='completed'
    items=api.outputs(pid)
    assert len(items)==1
    target=root/'result.png'
    if not target.exists():
        api.download(items[0],target)
    with Image.open(target) as img:
        pixel=img.convert('RGB').getpixel((100,100))
        assert img.size==(320,320) and all(abs(a-b)<=1 for a,b in zip(pixel,(231,165,72)))
    print('verified output',pixel,flush=True)
    audit=checked(admin.get(ADMIN+'/api/security',timeout=15))
    assert any(pid in row['detail'] and issued['id'] in row['detail'] for row in audit['events'])
    act('api_revoke',uid='gray-user',id=issued['id'])
    assert requests.get(WEB+'/api/jobs',headers=api.headers,cert=api.cert,timeout=15).status_code==401
    print('audit and revocation OK',flush=True)
