from pathlib import Path
import sys
import pytest
from deploy import provider_client as rpc, provider_worker as worker
from deploy.provider_service import Assets


@pytest.fixture
def native(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]/'deploy'))
    import provider_native
    return provider_native


def test_independent_sockets_and_proxy_only_registration(monkeypatch):
    monkeypatch.setenv('AM114_PROVIDERS', 'wan')
    monkeypatch.setattr(rpc.os.path,'exists',lambda p:p.endswith(('/mps.sock','/horse.sock')))
    enabled = rpc.enabled()
    assert 'TencentMPSVideoEnhance' in enabled and 'VolcengineVideoEnhance' not in enabled
    assert not any(n.startswith('114 ') for n in enabled)
    registry = {}
    worker.install(registry, enabled)
    assert len(registry)==5
    assert registry[worker.HORSE+'Preview Video'].OUTPUT_NODE
    assert all(cls.FUNCTION=='call_provider' for cls in registry.values())


def test_projection_registry():
    assert {key for key,_,_ in rpc.NATIVE.values()}==set(rpc.EXTENSIONS)
    assert 'Video Preprocess Mask Faces' not in rpc.NATIVE
    for name,(key,_,layout) in rpc.HANDLERS.items():
        assert rpc.route(name)==key and rpc.EXTRA[name][1]==len(layout)
        assert set(layout)<=set('PVSs-tnCBEIADga')


def test_same_job_only(native,tmp_path):
    store = Assets(tmp_path)
    ref = store.issue('ticket','synthetic')
    assert native.owned(store,ref)=='synthetic'
    other = tmp_path/'other'
    other.mkdir()
    with pytest.raises(ValueError):
        native.owned(Assets(other),ref)
    with pytest.raises(ValueError):
        native.owned(store,'../../task')


def test_no_vendor_urls_or_raw_ids(native,tmp_path):
    p = tmp_path/'clip.mp4'
    p.write_bytes(b'test')
    result = native.project('TencentMPSVideoEnhance',(str(p),'https://example.invalid','test-id'),tmp_path,Assets(tmp_path))
    assert result[0]==str(p) and result[1]=='' and result[2].startswith('am114-ticket-')
    with pytest.raises(ValueError):
        native.project('TencentMPSVideoEnhance',(__file__,'',''),tmp_path,Assets(tmp_path))


@pytest.mark.parametrize('key,value',[('callback_url','https://example.invalid'),('task_id','unowned'),
                                      ('extra_payload_json','{"endpoint":1}'),('output_base_name','../x')])
def test_override_denied(native,tmp_path,key,value):
    class Node:
        @staticmethod
        def INPUT_TYPES():
            return {'required':{key:('STRING',)}}
    with pytest.raises(ValueError):
        native.prepare('Wan 3.0 API Query Task',Node,{key:value},tmp_path,Assets(tmp_path))


def test_route_preserves_omni_receipts_and_legacy_inputs():
    group = rpc.methods.GROUP
    graph = {'1':dict(class_type=group)}
    assert rpc.dispatch_routes(graph,{'1':group})=={}
    graph['2'] = dict(class_type='ComfyUI-Seedance Upload Image Asset',inputs={'group_id':['1',0]})
    assert rpc.dispatch_routes(graph,{'1':group})=={'1':'114 '+group}
    graph['3'] = dict(class_type=rpc.methods.OMNI,inputs={'asset_01':['2',0]})
    assert rpc.dispatch_routes(graph,{'1':group})=={}

@pytest.mark.parametrize('kind', ['OmniVideo','Image2Video','Text2Video'])
def test_kling_v4_nodeoutput(native,monkeypatch,tmp_path,kind):
    from types import SimpleNamespace
    name = 'Comfyui-Kling-Wrapper Kling 4.0 '+kind
    class NodeOutput:
        result = ('https://example.invalid/clip.mp4','opaque-id')
    monkeypatch.setitem(sys.modules,'comfy_api.latest',SimpleNamespace(io=SimpleNamespace(NodeOutput=NodeOutput)))
    calls = []
    async def download(url,work,hosts):
        calls.append(url)
        return str(work/'result.mp4')
    monkeypatch.setattr(native.video,'download_result',download)
    assets = Assets(tmp_path)
    for result in (NodeOutput(),NodeOutput.result,{'result':NodeOutput.result}):
        path,ref = native.project(name,result,tmp_path,assets)
        assert path==str(tmp_path/'result.mp4') and assets.resolve('ticket',ref)=='opaque-id'
    assert calls==[NodeOutput.result[0]]*3
    with pytest.raises((ValueError,TypeError)):
        native.project(name,SimpleNamespace(result=NodeOutput.result),tmp_path,assets)
