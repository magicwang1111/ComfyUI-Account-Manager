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


def test_paused_batch_resumes_with_original_reference(tmp_path):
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
                raise APIError('api_prompt_paused')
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
