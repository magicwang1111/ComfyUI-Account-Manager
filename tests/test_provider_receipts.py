from contextlib import contextmanager, nullcontext
import io
import os
from pathlib import Path
import struct
import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock
import uuid

import pytest

from deploy import provider_service as service


JOB = 'abf26cf4-a581-4465-8161-669ba8dee08b'
REMOTE = 'ab153b49-21f7-4da3-9d01-67ab3d39c2f4'


def test_receipt_scope(tmp_path):
    def path(uid=111, job=JOB, node='23'):
        return service.receipt_path(tmp_path, uid, job, node)
    assert len({path(), path(uid=112), path(job=str(uuid.uuid4())), path(node='2:3'), path(node='2_3')}) == 5
    for bad in [dict(uid=0), dict(uid=True), dict(job='job'), dict(node='1.2'),
                dict(node='1/2'), dict(node='../x'), dict(node=''), dict(node='x'*161)]:
        with pytest.raises(ValueError):
            path(**bad)


def test_requires_private_state(monkeypatch, tmp_path):
    monkeypatch.setenv('STATE_DIRECTORY', str(tmp_path))
    with pytest.raises(ValueError):
        with service.reserve_receipt(111,JOB,'23'):
            pytest.fail('wrong state directory')


@pytest.mark.skipif(os.name != 'posix', reason='Linux service')
@pytest.mark.parametrize('key', ['wan', 'seedance'])
def test_durable_marker_does_not_allow_resubmission(monkeypatch,tmp_path,key):
    monkeypatch.setenv('AM114_ACCEPTANCE','1')
    monkeypatch.setattr(service,'Path',lambda path: tmp_path if path=='/var/lib' else Path(path))
    root=tmp_path/('am114-check-'+key)
    root.mkdir(mode=0o700)
    monkeypatch.setenv('STATE_DIRECTORY',str(root))
    if os.geteuid()==0:
        pytest.skip('non-root service')
    with service.reserve_receipt(111,JOB,'23',key) as fd:
        assert os.fstat(fd).st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        with service.reserve_receipt(111,JOB,'23',key):
            pytest.fail('duplicate')
    root.chmod(0o750)
    with pytest.raises(ValueError):
        with service.reserve_receipt(111,JOB,'24',key):
            pytest.fail('insecure state directory')


@pytest.mark.parametrize('value', [REMOTE, 'not a task', 'https://private.invalid/', 'x'*36, None])
def test_receipt_before_polling_contains_no_payload(tmp_path, value):
    calls=[]
    class Client:
        def create_video(self, request):
            calls.append(request)
            return SimpleNamespace(task_id=value, other='private')
    path=tmp_path/'receipt'
    with path.open('xb') as dest:
        service.capture_submission(Client,dest.fileno())
        result=Client().create_video('private')
        assert result.task_id==value
        assert path.read_bytes()==((REMOTE+'\n').encode() if value==REMOTE else b'')
        with pytest.raises(ValueError):
            Client().create_video('other')
    assert calls==['private']


def test_uncertain_acceptance_never_replays_and_storage_error_keeps_delivery(tmp_path,monkeypatch):
    class Native:
        def create_video(self):
            raise TimeoutError
    class Paid:
        def create_video(self):
            return SimpleNamespace(task_id=REMOTE)
    with (tmp_path/'receipt').open('xb') as dest:
        service.capture_submission(Native,dest.fileno())
        with pytest.raises(TimeoutError):
            Native().create_video()
        with pytest.raises(ValueError):
            Native().create_video()
        service.capture_submission(Paid,dest.fileno())
        with monkeypatch.context() as patch:
            patch.setattr(service.os,'fsync',MagicMock(side_effect=OSError))
            assert Paid().create_video().task_id==REMOTE
    assert not (tmp_path/'receipt').read_bytes().endswith(b'\n')


def test_receipt_survives_download_failure(tmp_path,monkeypatch,capsys):
    sock=MagicMock()
    sock.getsockopt.return_value=struct.pack('3i',123,111,111)
    sock.makefile.return_value=nullcontext(io.BytesIO(b'abc'))
    jobs=SimpleNamespace(workers={111}, reserve=lambda uid,obj:'task',key='wan')
    monkeypatch.setattr(service.socket,'SO_PEERCRED',17,raising=False)
    monkeypatch.setattr(service.rpc,'receive',lambda stream:dict(prompt=JOB,node='23',name=service.HAPPY,size=3))
    sent=[]
    monkeypatch.setattr(service.rpc,'send',lambda conn,data:sent.append(data))
    @contextmanager
    def reserve(uid,job,node,key):
        assert key == 'wan'
        with service.receipt_path(tmp_path,uid,job,node).open('xb') as output:
            yield output.fileno()
    def execute(key,name,directory,source,target,fd,audit):
        assert audit == (111, JOB, "23")
        assert key=='wan' and name==service.HAPPY
        os.write(fd,(REMOTE+'\n').encode())
        raise subprocess.CalledProcessError(service.rpc.faults.CODES['result'][0],'private')
    monkeypatch.setattr(service,'reserve_receipt',reserve)
    monkeypatch.setattr(service,'execute',execute)
    service.serve(sock,jobs,threading.BoundedSemaphore(1))
    assert sent==[{'status':'send'},{'status':'failed','code':'result'}]
    log=capsys.readouterr().out
    assert f'receipt {JOB} 23 saved' in log and REMOTE not in log and 'private' not in log
    assert service.receipt_path(tmp_path,111,JOB,'23').read_bytes()==(REMOTE+'\n').encode()


@pytest.mark.parametrize('value', ['cgt-20261229201100-demo', 'cgt-x\n', 'cgt-x/y', None, REMOTE, 'cgt-'+'x'*157])
def test_omni_receipt_only_records_ark_id(tmp_path, value):
    calls = []
    def submit(client, model, payload, provider):
        calls.append(provider)
        return {'id': value, 'content': 'private'}
    native = SimpleNamespace(submit_video_generation=submit)
    dest = tmp_path/'receipt'
    with dest.open('xb+') as stream:
        service.capture_submission(native, stream.fileno(), service.OMNI)
        assert native.submit_video_generation(None, 'demo', {}, provider='ark')['id'] == value
        ok = value == 'cgt-20261229201100-demo'
        assert dest.read_bytes() == ((value+'\n').encode() if ok else b'')
        if hasattr(os, 'pread'):
            assert service.saved_receipt(stream.fileno(), service.OMNI) == ok
        with pytest.raises(ValueError):
            native.submit_video_generation(None, 'demo', {}, provider='ark')
    assert calls == ['ark']


def test_omni_unknown_submission_cannot_be_repeated(tmp_path):
    submit = MagicMock(side_effect=TimeoutError)
    native = SimpleNamespace(submit_video_generation=submit)
    with (tmp_path/'receipt').open('xb') as stream:
        service.capture_submission(native, stream.fileno(), service.OMNI)
        with pytest.raises(TimeoutError):
            native.submit_video_generation()
        with pytest.raises(ValueError):
            native.submit_video_generation()
    submit.assert_called_once()
    assert (tmp_path/'receipt').read_bytes() == b''
