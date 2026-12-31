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
