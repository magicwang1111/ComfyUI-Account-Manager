import os
from pathlib import Path

import httpx
import pytest

from deploy import recover_114_happywan as recovery


TASK='82336602-feab-4006-941f-4d0d2bace137'
HOST='dashscope-result-bj.oss-cn-beijing.aliyuncs.com'
URL='https://dashscope-a717.oss-accelerate.aliyuncs.com/clip.mp4?signature=private'


@pytest.mark.skipif(os.name != 'posix',reason='Requires O_NOFOLLOW and Unix modes')
def test_receipt_exact_private_and_complete(tmp_path):
    path=tmp_path/'test.task'
    for body in ['',TASK,TASK+'\n\n','Z'*36+'\n','../'+'x'*33+'\n']:
        path.write_text(body)
        path.chmod(0o600)
        with pytest.raises(ValueError):
            recovery.accepted(path)
    path.write_text(TASK+'\n')
    assert recovery.accepted(path)==TASK
    path.chmod(0o644)
    with pytest.raises(ValueError):
        recovery.accepted(path)
    path.chmod(0o600)
    link=tmp_path/'alias'
    link.symlink_to(path)
    with pytest.raises(OSError):
        recovery.accepted(link)
    os.link(path,tmp_path/'copy')
    with pytest.raises(ValueError):
        recovery.accepted(path)


@pytest.mark.parametrize('state',['RUNNING','FAILED','PENDING','SUCCEEDED','CANCELED','CANCELLED'])
def test_query_only_accepted_id(state,capsys):
    calls=[]
    def respond(request):
        calls.append((request.method,str(request.url)))
        return httpx.Response(200,json={'output':dict(task_id=TASK,task_status=state,orig_prompt='private',video_url=URL)})
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        out=recovery.describe(client,'dashscope.aliyuncs.com',TASK)
    assert out['task_status']==state
    assert calls==[('GET','https://dashscope.aliyuncs.com/api/v1/tasks/'+TASK)]
    assert capsys.readouterr().out=='wan_status '+state+'\n'


@pytest.mark.parametrize('status,task,code', [('SUCCEEDED',TASK+'x',200), ('unknown',TASK,200),
    ('SUCCEEDED',TASK,302), ('SUCCEEDED',TASK,500)])
def test_cannot_follow_another_task_or_redirect(status,task,code,capsys):
    calls=[]
    def respond(request):
        calls.append(request.method)
        return httpx.Response(code,headers={'Location':URL},json={'output':dict(task_id=task,task_status=status)})
    with httpx.Client(transport=httpx.MockTransport(respond),follow_redirects=True) as client:
        with pytest.raises(ValueError):
            recovery.describe(client,'dashscope.aliyuncs.com',TASK)
    assert calls==['GET'] and not capsys.readouterr().out


@pytest.mark.asyncio
async def test_fetch_saves_once_and_never_overwrites(monkeypatch,tmp_path,capsys):
    monkeypatch.setenv('AM114_VIDEO_HOSTS',HOST)
    dest=tmp_path/'saved.mp4'
    output=dict(task_status='SUCCEEDED',video_url=URL)
    calls=[]
    async def download(url,root,hosts):
        assert url==URL
        calls.append(1)
        p=Path(root)/'sample.mp4'
        p.write_bytes(b'movie')
        return p
    monkeypatch.setattr(recovery.video,'download_result',download)
    for bad in [dict(output,task_status='RUNNING'),dict(output,video_url=URL.replace('a717','unapproved'))]:
        with pytest.raises(ValueError):
            await recovery.fetch(bad,dest)
    await recovery.fetch(output,dest)
    assert dest.read_bytes()==b'movie' and dest.stat().st_nlink==1
    with pytest.raises(ValueError):
        await recovery.fetch(output,dest)
    assert calls==[1] and list(tmp_path.iterdir())==[dest]
    assert capsys.readouterr().out=='recovered_bytes 5\n'
