"""Focused, offline tests for the production 114 extensions."""
import base64
import io
from types import SimpleNamespace

import pytest
from PIL import Image
from deploy import provider_fields as f, provider_extra as extra, provider_worker as worker
from deploy import provider_client as client, provider_faults as faults, canvas_114
from monitor.canvas_tracking import failure_fields


@pytest.mark.parametrize('node,provider',[(f.SDK,'llm'),(f.GEMINI,'llm'),(f.CAPTIONS,'llm'),
                                          (f.QIMAGE,'llm'),(f.ADVANCED,'banana')])
def test_exact_route(monkeypatch,node,provider):
    monkeypatch.setenv('AM114_PROVIDERS',provider)
    assert client.route(node)==provider and node in client.enabled()
    monkeypatch.setenv('AM114_PROVIDERS','wan')
    assert node not in client.enabled()


def test_slots():
    assert f.dynamic(f.QIMAGE,'reference_images.image9')
    assert not f.dynamic(f.QIMAGE,'reference_images.image10')
    assert f.dynamic(f.ADVANCED,'references.reference_13')
    assert not f.dynamic(f.ADVANCED,'references.reference_14')
    assert not f.dynamic(f.GEMINI,'input_path')


def test_page_scope():
    schema={'required':{'prompt':None}}
    p=worker.parameters(schema,{'prompt':'读取 https://www.tiktok.com/@public/video/12345678901234'},f.GEMINI)
    assert p['public_video']=='public/video/12345678901234' and 'https:' not in p['prompt']
    with pytest.raises(ValueError):
        worker.parameters(schema,{'prompt':'https://www.tiktok.com.invalid/@public/video/12345678901234'},f.GEMINI)


def test_qwen_request(monkeypatch):
    pytest.importorskip('torch')
    pic=io.BytesIO()
    Image.new('RGBA',(12,10),(1,2,3,0)).save(pic,'PNG')
    calls=[]
    def post(url,key,body,**kwargs):
        calls.append((url,body))
        return {'data':[{'b64_json':base64.b64encode(pic.getvalue()).decode()}]}
    monkeypatch.setattr(extra,'post',post)
    monkeypatch.setattr(extra,'import_module',lambda _:SimpleNamespace(resolve_bailian_config=lambda:
        dict(base_url='https://dashscope.aliyuncs.com',api_key='dummy')))
    params=dict(model='qwen-image-3.0',prompt='square',seed=-1,n=1)
    for invalid in [dict(n=7),dict(size='9x9'),dict(base_url='example'),dict(image_urls='other'),dict(api_key='other')]:
        with pytest.raises(faults.Failure):
            extra.invoke('test',f.QIMAGE,{**params,**invalid},None)
    images,masks,info=extra.invoke('test',f.QIMAGE,params,None)
    assert len(calls)==1 and calls[0][0]=='https://dashscope.aliyuncs.com/compatible-mode/v1/images/generations'
    assert 'seed' not in calls[0][1] and calls[0][1]['response_format']=='b64_json'
    assert images[0].shape==(1,10,12,3) and masks[0].min()==1 and 'dummy' not in info


@pytest.mark.parametrize('code', ['imm','ims','reference','history','capability'])
def test_monitor(code):
    event=dict(node_type='GoumeiReferencePack',node_id='132',exception_message=faults.public_message(code))
    evidence=canvas_114.history_status(dict(status=dict(status_str='error',messages=[('execution_error',event)])))
    fields=failure_fields(evidence)
    assert fields['error_code']==code and fields['node_type']=='GoumeiReferencePack'
