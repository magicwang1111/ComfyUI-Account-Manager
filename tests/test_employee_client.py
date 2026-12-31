import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'client'))
from comfy_am import APIError, ComfyClient, inspect_workflow
from comfy_am.cli import main
from comfy_am.batch import batch


def test_sdk_journal_and_batch(tmp_path,monkeypatch,capsys):
    jobs={}
    calls=[]
    def transport(method,path,**kw):
        if path=='/am/api/prompt':
            rid=kw['rid']
            assert rid not in jobs
            assert any(r['request_id']==rid for r in client.pending())
            jobs[rid]=str(len(jobs)+1)
            calls.append(path)
            raise TimeoutError
        if path.startswith('/am/api/requests/'):
            rid=path.split('/')[-1]
            return dict(prompt_id=jobs[rid])
        if path=='/am/api/capabilities':
            return {'inflight':2}
        if path=='/am/api/validate':
            return {'valid':True}
        if path=='/am/api/uploads':
            return []
        if path=='/upload/image':
            return dict(name=kw['upload'].name,subfolder='')
        if path.startswith('/api/jobs/'):
            return dict(status='completed')
        if path.startswith('/history/'):
            return {path.split('/')[-1]:{'outputs':{'1':{'video':[[{'filename':'test.mp4'}]]}}}}
        if path.startswith('/view?'):
            kw['download'].write_bytes(b'content')
            return {}
        raise AssertionError(path)
    client=ComfyClient(transport,tmp_path/'db')
    graph={'2':{'class_type':'LoadImage','inputs':{'image':'x'}}}
    first=client.submit(graph)
    restarted=ComfyClient(transport,tmp_path/'db')
    assert restarted.pending()[0]['prompt_id']==first.prompt_id
    assert restarted.submit(graph,first.request_id).prompt_id==first.prompt_id
    assert restarted.submit(graph).prompt_id!=first.prompt_id
    assert len(calls)==2
    src=tmp_path/'测试 空格'
    src.mkdir()
    for i in range(5):
        (src/f'商品 {i}.jpg').write_bytes(b'image')
    rows=batch(client,graph,src,tmp_path/'结果','2',maximum=2)
    assert all(Path(row['files'][0]).read_bytes()==b'content' for row in rows)
    assert batch(client,graph,src,tmp_path/'结果','2',resume=True)==rows
    assert len(calls)==7
    assert not list(tmp_path.rglob('*.part'))
    monkeypatch.setattr(ComfyClient,'from_local_auth',lambda:client)
    path=tmp_path/'工作流 示例.json'
    path.write_text(json.dumps(graph),'utf8')
    assert main(['submit',str(path),'--json'])==0
    assert json.loads(capsys.readouterr().out)['data']['prompt_id']=='8'
    path.write_text('{"nodes": []}','utf8')
    assert inspect_workflow(path)['format']=='canvas'
    assert main(['workflow','validate',str(path),'--json'])==2
    assert json.loads(capsys.readouterr().out)['error']=='canvas_format'
    assert main(['submit','--json'])==2
    assert json.loads(capsys.readouterr().out)['error']=='invalid_arguments'


def test_uncertain_upload_and_post(tmp_path):
    sent=[]
    def transport(method,path,**kwargs):
        sent.append(method)
        if method=='POST':
            raise APIError('network_error')
        raise APIError('request_not_found')
    c=ComfyClient(transport,tmp_path/'db')
    for _ in range(2):
        with pytest.raises(APIError) as caught:
            c.submit({'1':{'class_type':'X'}},'stable')
        assert caught.value.data['request_id']=='stable'
    assert sent==['POST','GET','GET']
    assert c.pending()[0]['state']=='sending'


@pytest.mark.parametrize('refusal',['api_prompt_paused','api_ip_denied','api_key_revoked','local_device'])
def test_paused_batch_resumes_with_original_reference(tmp_path,refusal):
    from comfy_am import outputs
    from monitor.employee_nodes import public
    link='/api/view?type=output&filename=test.mp4&subfolder=folder&token=hidden'
    safe=public([link,'https://external.invalid/media'])
    assert 'hidden' not in str(safe) and 'external' not in str(safe)
    assert list(outputs(safe))==[dict(type='output',filename='test.mp4',subfolder='folder')]
    folder=tmp_path/'input'
    folder.mkdir()
    (folder/'商品 1.png').write_bytes(b'test')
    target=tmp_path/'batch'
    graph={'2':dict(class_type='LoadImage',inputs={})}
    sent=[]
    files=[]
    def call(method,path,**opts):
        if path=='/am/api/uploads':
            return []
        if path=='/upload/image':
            files.append(opts['upload'])
            return dict(name='server.png')
        if path=='/am/api/validate':
            return dict(valid=True)
        if path=='/am/api/capabilities':
            return dict(inflight=1)
        if path=='/am/api/prompt':
            sent.append(opts['rid'])
            if len(sent)==1:
                raise APIError(refusal)
            return dict(prompt_id='job')
        if path=='/api/jobs/job':
            return dict(status='completed')
        if path=='/history/job':
            return {'job':{'outputs':{'video_url':safe}}}
        if path.startswith('/view?'):
            opts['download'].write_bytes(b'video')
            return {}
        raise AssertionError(path)
    c=ComfyClient(call,tmp_path/'db')
    assert batch(c,graph,folder,target,'2')[0]['state']=='deferred'
    done=batch(c,graph,folder,target,'2',resume=True)[0]
    assert len(files)==1 and sent==[done['request_id']]*2
    assert Path(done['files'][0]).name=='商品 1.mp4'
    with pytest.raises(APIError):
        batch(c,graph,folder,target,'3',resume=True)


def test_reconciliation_and_upload_rejection(tmp_path):
    calls=[]
    def transport(method,path,**kwargs):
        calls.append(path)
        if path=='/am/api/capabilities':
            return dict(inflight=1)
        if path=='/am/api/uploads':
            return []
        if path=='/upload/image':
            raise APIError('too_large')
        if path=='/am/api/prompt':
            return dict(prompt_id='job')
        assert path=='/api/jobs/job'
        return dict(status='failed',error_code='arkcreate',reconciliation_required=True)
    c=ComfyClient(transport,tmp_path/'db')
    graph={'2':dict(class_type='LoadImage',inputs={})}
    for method in (lambda rid:c.submit(graph,rid),c.recover):
        with pytest.raises(APIError) as err:
            method('am_live_placeholder')
        assert err.value.data['error']=='invalid_request_id' and 'am_live_' not in str(err.value.data)
    assert not calls and not c.pending()
    job=c.submit(graph,'original')
    with pytest.raises(APIError) as err:
        job.wait()
    assert err.value.data['error']=='reconciliation_required'
    assert c.pending()[0]['state']=='reconciliation_required'
    src=tmp_path/'images'
    src.mkdir()
    (src/'1.png').write_bytes(b'image')
    row=batch(c,graph,src,tmp_path/'output','2')[0]
    assert row['state']=='failed' and row['error']=='too_large'
    assert calls.count('/am/api/prompt')==1


def test_recover_without_local_digest(tmp_path):
    state=dict(prompt_id='j',state='accepted',detail_status='running')
    def transport(method,path,**kwargs):
        assert method=='GET'
        return state
    c=ComfyClient(transport,tmp_path/'db')
    assert c.recover('rid').prompt_id=='j'
    assert c.pending()==[dict(request_id='rid',prompt_id='j',state='accepted')]
    with pytest.raises(APIError) as err:
        c.submit({'1':{'class_type':'X'}},'rid')
    assert err.value.data['error']=='idempotency_conflict'
    state.update(detail_status='failed',reconciliation_required=True)
    c.recover('rid')
    assert c.pending()[0]['state']=='reconciliation_required'
    state.update(detail_status='completed',reconciliation_required=False)
    c.recover('rid')
    assert not c.pending()
    state.update(prompt_id=None,detail_status='reconciliation_required',state='reconciliation_required')
    with pytest.raises(APIError) as err:
        c.recover('other')
    assert err.value.data['error']=='reconciliation_required'
    assert c.pending()==[dict(request_id='other',prompt_id=None,state='reconciliation_required')]


def test_unknown_post_then_denied_lookup_never_reposts(tmp_path):
    src=tmp_path/'src'
    src.mkdir()
    for name in ('a','b','c'):
        (src/(name+'.png')).write_bytes(b'png')
    attempts=[]
    def transport(method,path,**kwargs):
        if path=='/am/api/capabilities':
            return dict(inflight=1)
        if path=='/am/api/uploads':
            return []
        if path=='/upload/image':
            if kwargs['upload'].stem=='a':
                raise APIError('upload_unconfirmed')
            return dict(name='b.png')
        if path=='/am/api/validate':
            return dict(valid=True)
        if path=='/am/api/prompt':
            attempts.append(kwargs['rid'])
            raise TimeoutError
        assert path.startswith('/am/api/requests/')
        raise APIError('api_ineligible')
    c=ComfyClient(transport,tmp_path/'db')
    for resume in (False,True):
        rows=batch(c,{'2':dict(class_type='LoadImage',inputs={})},src,tmp_path/'out','2',resume=resume)
        assert [r['state'] for r in rows]==['uploading','sending','new']
        assert attempts==[rows[1]['request_id']]


def test_mac_portable_paths(tmp_path,monkeypatch):
    import comfy_am as sdk
    from types import SimpleNamespace
    contents=tmp_path/'用户 下载'/'Comfy AM.app'/'Contents'
    helper=contents/'MacOS/ComfyAM'
    monkeypatch.setattr(sdk,'sys',SimpleNamespace(platform='darwin',frozen=True,executable=str(contents/'MacOS/comfy-am')))
    assert sdk._mac_helper()==helper
    monkeypatch.setattr(sdk,'sys',SimpleNamespace(platform='darwin'))
    monkeypatch.setattr(sdk,'__file__',str(contents/'Resources/comfy_am/__init__.py'))
    assert sdk._mac_helper()==helper


def test_mac_selected_without_exposing_credential(tmp_path,monkeypatch):
    import comfy_am as sdk
    from types import SimpleNamespace
    helper=tmp_path/'Comfy AM.app/Contents/MacOS/ComfyAM'
    monkeypatch.setattr(sdk,'sys',SimpleNamespace(platform='darwin'))
    monkeypatch.setattr(Path,'home',classmethod(lambda cls:tmp_path))
    monkeypatch.setattr(sdk,'MAC_HELPER',helper)
    client=ComfyClient.from_local_auth()
    assert client.journal==tmp_path/'Library/Application Support/ComfyAM/jobs.sqlite3'
    with pytest.raises(APIError) as err:
        client.me()
    assert err.value.data['error']=='mac_missing'
    helper.parent.mkdir(parents=True)
    helper.touch()
    calls=[]
    def run(cmd,**kw):
        assert cmd==[str(helper),'--rpc'] and kw['creationflags']==0
        assert b'credential' not in kw['input']
        calls.append(json.loads(kw['input']))
        return SimpleNamespace(stdout=b'{"eligible":true}' if len(calls)==1 else b'{"credential":"test-marker"}')
    monkeypatch.setattr(sdk,'subprocess',SimpleNamespace(run=run,SubprocessError=RuntimeError))
    assert client.me()['eligible'] and calls[0]['path']=='/am/api/me'
    with pytest.raises(APIError) as err:
        client.call('ACTIVATE','/am/api/me')
    assert err.value.data['error']=='local_auth' and 'test-marker' not in str(err.value.data)
    assert b'test-marker' not in client.journal.read_bytes()



def test_mac_python_transport(tmp_path,monkeypatch):
    from types import SimpleNamespace
    from comfy_am import mac_keychain as mac
    monkeypatch.setattr(mac,'sys',SimpleNamespace(platform='darwin'))
    account='D'*40
    label='MAC-ABCD123456'
    key='am_live_'+'c'*24+'.'+'w'*43
    identities=f'  1) {account} "{label}"\n'.encode()
    storage={}
    requests=[]
    def keychain(identity,update=None):
        assert identity==account
        if update:
            storage[identity]=update
        if identity not in storage:
            raise APIError('local_auth')
        return storage[identity]
    def run(args,stdin=b''):
        if args[0]=='/usr/bin/security':
            return identities
        assert args[:2]==['/usr/bin/curl','-q'] and '--noproxy' in args
        assert key not in repr(args) and not set(args)&{'--location','-L','-k','--insecure'}
        assert args[args.index('--cert')+1]==label
        requests.append(args[-1])
        if args[-1].endswith('/activate'):
            assert stdin==b'X-AM-Install: 1\n'
            result=dict(credential=key)
        else:
            assert stdin.startswith(('Authorization: Bearer '+key+'\n').encode())
            if '--output' in args:
                Path(args[args.index('--output')+1]).write_bytes(b'media')
                return b'\n200\timage/png'
            if '--form' in args:
                media=args[args.index('--form')+1].split('@')[1]
                assert Path(media).read_bytes()==b'original' and media.endswith('.png')
            if '--data-binary' in args:
                assert b'Idempotency-Key: once' in stdin
                assert json.loads(Path(args[args.index('--data-binary')+1][1:]).read_bytes())=={'prompt':{}}
            result=dict(eligible=True)
        return json.dumps(result).encode()+b'\n200\tapplication/json; charset=utf-8'
    monkeypatch.setattr(mac,'_keychain',keychain)
    monkeypatch.setattr(mac,'_run',run)
    with pytest.raises(APIError,match='尚未激活'):
        mac.transport('GET','/am/api/me')
    assert not requests
    assert mac.transport('ACTIVATE','/am/api/me')=={'eligible':True}
    assert requests==[mac.BASE+'/am/api/activate',mac.BASE+'/am/api/me']
    assert mac.transport('GET','/am/api/me')['eligible']
    assert requests.count(mac.BASE+'/am/api/activate')==1
    image=tmp_path/'中文 ,分号;.png'
    image.write_bytes(b'original')
    mac.transport('POST','/upload/image',upload=image)
    mac.transport('POST','/am/api/prompt',rid='once',body={'prompt':{}})
    target=tmp_path/'结果.png'
    mac.transport('GET','/view?filename=image',download=target)
    assert target.read_bytes()==b'media'
    with pytest.raises(APIError):
        mac.transport('GET','https://example.invalid/')
    with pytest.raises(APIError):
        mac.transport('POST','/am/api/prompt',rid='bad\nheader')
    for code,raw in [(200,key.encode()),(302,b'{}'),(403,json.dumps(dict(error='api_ip_denied')).encode())]:
        with pytest.raises(APIError) as err:
            mac._response(raw,code,b'application/json',key)
        assert key not in str(err.value.data)
        if code==403:
            assert err.value.data['error']=='api_ip_denied'
    monkeypatch.setattr(mac,'_run',lambda args: b'' if '-v' in args else identities.rstrip()+b' (CSSMERR_TP_NOT_TRUSTED)')
    assert mac._identity()==(account,label)
    chain=tmp_path/'Library/Keychains/login.keychain-db'
    chain.parent.mkdir(parents=True)
    chain.touch()
    monkeypatch.setattr(mac.Path,'home',lambda:tmp_path)
    def matches_in_login(args):
        if args[-1]!=str(chain):
            return b'0 valid identities found\n'
        assert args[1:4]==['find-identity','-p','ssl-client']
        return identities*2  # Both matching and valid sections list the same identity.
    monkeypatch.setattr(mac,'_run',matches_in_login)
    assert mac._identity()==(account,label)
    for reason in (b'CSSMERR_TP_CERT_EXPIRED',b'CSSMERR_TP_CERT_REVOKED',b'CSSMERR_TP_TRUST_SETTING_DENY'):
        monkeypatch.setattr(mac,'_run',lambda args:b'' if '-v' in args else identities.rstrip()+b' ('+reason+b')')
        with pytest.raises(APIError) as denied_identity:
            mac._identity()
        assert denied_identity.value.data['error']=='local_device'
    def denied(*args,**kwargs):
        raise APIError('mac_keychain')
    with pytest.raises(APIError) as error:
        ComfyClient(denied,tmp_path/'api.sqlite').doctor()
    checks=error.value.data['checks']
    assert not checks['local_auth'] and checks['https'] is None
    monkeypatch.setattr(mac,'_run',lambda *_: identities*2)
    with pytest.raises(APIError) as err:
        mac.transport('ACTIVATE','/am/api/me')
    assert err.value.data['error']=='multiple_devices'


def test_mac_registered_preflight_zero_identities(tmp_path,monkeypatch):
    from types import SimpleNamespace
    from comfy_am import mac_keychain as mac
    monkeypatch.setattr(mac,'sys',SimpleNamespace(platform='darwin'))
    monkeypatch.setattr(mac.Path,'home',lambda:tmp_path)
    label='MAC-123456789A'
    fp='c'*64
    calls=[]
    def run(args,stdin=b''):
        if args[0]=='/usr/bin/security':
            return b'0 valid identities found'
        calls.append(args[-1])
        assert args[args.index('--cert')+1]==label and stdin==b'X-AM-Install: 1\n'
        assert args[-1]==mac.BASE+'/am/api/device-check'
        result=dict(asset=label,certificate=fp,account='D'*40)
        return json.dumps(result).encode()+b'\n200\tapplication/json'
    monkeypatch.setattr(mac,'_run',run)
    with pytest.raises(APIError,match='证书'):
        mac.device_check(label,'a'*64)
    assert not mac._selector().exists()
    assert mac.device_check(label,fp)['device_valid']
    assert mac._identity()==('D'*40,label)
    assert len(calls)==2 and 'am_live_' not in mac._selector().read_text()
    for bad in ('CSSMERR_TP_CERT_EXPIRED','CSSMERR_TP_CERT_REVOKED','CSSMERR_TP_TRUST_SETTING_DENY'):
        monkeypatch.setattr(mac,'_run',lambda args:f'  1) {"D"*40} "{label}" ({bad})'.encode())
        with pytest.raises(APIError) as err:
            mac.device_check(label,fp)
        assert err.value.data['error']=='mac_identity_rejected'
        with pytest.raises(APIError,match='证书'):
            mac._identity()
    entry=f'  1) {"D"*40} "{label}" (CSSMERR_TP_NOT_TRUSTED)\n'.encode()
    monkeypatch.setattr(mac,'_run',lambda args:entry*2)
    assert mac._identity()==('D'*40,label)
    other=entry.replace(b'D'*40,b'E'*40)
    for listing in (entry+other,other,entry.rstrip()+b' (unknown)'):
        monkeypatch.setattr(mac,'_run',lambda args:listing)
        with pytest.raises(APIError) as blocked:
            mac._identity()
        assert blocked.value.data['error'] in ('multiple_devices','mac_identity_rejected')
    import comfy_am as sdk
    for failure in ('mac_identity_rejected','mac_identity_unavailable','tls_verification_failed'):
        def denied(*args,**kwargs):
            raise APIError(failure)
        with pytest.raises(APIError) as error:
            ComfyClient(denied,tmp_path/'api.sqlite').doctor()
        checks=error.value.data['checks']
        assert not checks['https'] and not checks['local_auth']
        assert failure in sdk.PRE_ADMISSION
    for code in [58,60,7]:
        def failed(args,stdin=b''):
            if args[0]=='/usr/bin/security':return b''
            raise mac.subprocess.CalledProcessError(code,args)
        monkeypatch.setattr(mac,'_run',failed)
        with pytest.raises(APIError) as err:
            mac.device_check(label,fp)
        assert err.value.data['error']=={58:'mac_identity_unavailable',60:'tls_verification_failed',7:'network_error'}[code]
