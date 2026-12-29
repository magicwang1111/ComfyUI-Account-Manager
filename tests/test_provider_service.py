import io
import os
import socket
import struct
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from deploy import provider_client as rpc, provider_service as service

NAME = 'ComfyUI-LLM GPT'


def pair():
    prompt = str(uuid.uuid4())
    return (dict(op='grant', prompt=prompt, nodes={'21:7':NAME}, slot=2),
            dict(op='run', prompt=prompt, node='21:7', size=25, name=NAME))


def test_identity_and_once(monkeypatch):
    grants = service.Grants('llm', 102, {1:120,2:121})
    grant, run = pair()
    for uid, obj in [(120, grant), (102,dict(grant,nodes={'3':'ComfyUI-GPT-image Edit'})),
                     (102,dict(grant,slot=3)),(102,dict(grant,prompt='untrusted'))]:
        with pytest.raises(ValueError):
            grants.accept(uid,obj)
    assert not grants.accept(102,grant)
    for uid, obj in [(102,grant),(120,run),(102,run),(121,dict(run,name='ComfyUI-LLM Claude')),
                     (121,dict(run,node='99')),(121,dict(run,size=2**31))]:
        with pytest.raises(ValueError):
            grants.accept(uid,obj)

    def consume(_):
        try:
            return grants.accept(121,run)
        except ValueError:
            return False
    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(consume, range(50)))==1
    with pytest.raises(ValueError):
        grants.accept(102,grant)
    grant, run = pair()
    grants.accept(102, grant)
    monkeypatch.setattr(time, 'monotonic', lambda:1e13)
    with pytest.raises(KeyError):
        grants.accept(121,run)


def test_routes(monkeypatch):
    monkeypatch.delenv('AM114_ACCEPTANCE',raising=False)
    monkeypatch.delenv('AM114_PROVIDERS',raising=False)
    assert not rpc.enabled()
    body = {'prompt':{'2':dict(class_type=NAME,inputs={'user_prompt':'private'}),
                      '1':dict(class_type='EmptyImage'), '3':dict(class_type='ComfyUI-LLM Claude')}}
    path = '/run/am114-canvas-1/editor.sock'
    with pytest.raises(ValueError):
        rpc.authorize(body,path)
    monkeypatch.setenv('AM114_PROVIDERS','llm,dream')
    assert NAME in rpc.enabled() and 'ComfyUI-GPT-image Edit' not in rpc.enabled()
    calls = []
    monkeypatch.setattr(rpc,'control',lambda *args:calls.append(args))
    for bad in ('/run/am114-canvas-9/editor.sock', '/tmp/test.sock'):
        with pytest.raises(ValueError):
            rpc.authorize(body,bad)
    rpc.authorize(body,path)
    assert calls == [('llm',dict(op='grant',slot=1,prompt=body['prompt_id'],nodes={'2':NAME,'3':'ComfyUI-LLM Claude'}))]
    assert 'private' not in str(calls)


def test_frames():
    a,b = socket.socketpair()
    with a,b,b.makefile('rb') as stream:
        rpc.send(a,{'data':'测试'})
        assert rpc.receive(stream)=={'data':'测试'}
    for data in (b'',struct.pack('!I',100000),struct.pack('!I',20)+b'{}'):
        with pytest.raises((ValueError,struct.error)):
            rpc.receive(io.BytesIO(data))
    with pytest.raises(ValueError):
        rpc.transfer(io.BytesIO(b'bad'),io.BytesIO(),4)


def test_egress():
    with socket.socket(socket.AF_INET) as sock:
        service.network_policy('socket.connect',(sock,('1.1.1.1',443)))
        for addr in [('127.0.0.1',443),('172.16.4.114',443),('10.0.0.1',80),('1.1.1.1',22)]:
            with pytest.raises(ValueError):
                service.network_policy('socket.connect',(sock,addr))
