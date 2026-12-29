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


def test_deduplication_and_job_boundaries():
    jobs = service.Jobs('llm',{120,121})
    run = dict(op='run',prompt=str(uuid.uuid4()),node='21:7',size=25,name=NAME)
    for uid,obj in [(0,run),(119,run),(120,dict(run,name='ComfyUI-GPT-image Edit')),
                    (120,dict(run,node='?')),(121,dict(run,size=2**31))]:
        with pytest.raises(ValueError):
            jobs.reserve(uid,obj)

    def consume(_):
        try:
            return jobs.reserve(121,run)
        except ValueError:
            return None
    with ThreadPoolExecutor(8) as pool:
        accepted = [result for result in pool.map(consume,range(50)) if result]
    assert len(accepted)==1
    assert jobs.reserve(120,run)!=accepted[0]
    assert jobs.reserve(121,dict(run,node='234'))==accepted[0]
    assert jobs.reserve(121,dict(run,prompt=str(uuid.uuid4())))!=accepted[0]
    for _,directory,_ in jobs.jobs.values():
        directory.cleanup()


def test_asset_scope(tmp_path):
    one,two = tmp_path/'one',tmp_path/'two'
    one.mkdir()
    two.mkdir()
    a,b = service.Assets(one),service.Assets(two)
    ref = a.issue('asset','asset://asset-123')
    assert a.resolve('asset',ref)=='asset://asset-123'
    with pytest.raises(ValueError):
        a.resolve('group',ref)
    with pytest.raises(ValueError):
        b.resolve('asset',ref)
    with pytest.raises(ValueError):
        a.resolve('asset','../one/'+ref)


def test_routes(monkeypatch):
    monkeypatch.delenv('AM114_PROVIDERS',raising=False)
    assert not rpc.enabled()
    monkeypatch.setenv('AM114_PROVIDERS','llm,dream,wan')
    assert {rpc.AGENT, rpc.CONCAT, NAME} <= rpc.enabled()
    assert rpc.route(rpc.AGENT)=='llm'
    assert 'ComfyUI-GPT-image Edit' not in rpc.enabled()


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
