import io
import socket
import ssl
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from deploy import provider_client as client, provider_faults as faults, provider_service as service
from monitor import canvas_tracking


@pytest.mark.parametrize('status,code', [(400, 'request'), (401, 'auth'), (402, 'quota'),
    (403, 'permission'), (408, 'timeout'), (413, 'media'), (422, 'request'), (429, 'rate'), (502, 'response')])
def test_status_never_retains_private_response(status, code):
    response = httpx.Response(status, request=httpx.Request('POST','https://example.invalid/private'))
    with pytest.raises(faults.Failure) as raised:
        faults.call('unknown', 'safe', response.raise_for_status)
    assert raised.value.code == code and str(raised.value) == 'safe'
    assert raised.value.__context__ is None and raised.value.__cause__ is None
    native = type('OpcError', (Exception,), {'__module__':'_am114_provider.opc'})
    assert faults.classify(native(f'HappyWan HTTP {status}: private')) == code
    assert faults.classify(RuntimeError(f'HappyWan HTTP {status}: private')) == 'unknown'


def test_nested_network_and_safe_exit_codes():
    assert set(faults.CODES) == set(canvas_tracking.FAILURES)
    for cause, code in [(socket.gaierror(), 'dns'), (ssl.SSLError(), 'tls'),
                        (ConnectionRefusedError(), 'network'), (httpx.ReadTimeout('private'), 'timeout')]:
        outer = httpx.ConnectError('private')
        outer.__cause__ = cause
        assert faults.classify(outer) == code
    exc = ValueError('private')
    exc.__cause__ = exc
    assert faults.classify(exc) == 'unknown'
    assert faults.classify(subprocess.CalledProcessError(1, 'private')) == 'unknown'
    for code, (rc, _) in faults.CODES.items():
        assert faults.classify(subprocess.CalledProcessError(rc, 'private')) == code
    assert 'private' not in faults.public_message('private')


@pytest.mark.parametrize('code', [*faults.CODES, None, [], 'private'])
def test_rpc_emits_only_a_public_message(code, tmp_path, monkeypatch):
    sock = MagicMock()
    sock.__enter__.return_value = sock
    monkeypatch.setattr(client.socket, 'AF_UNIX', 1, raising=False)
    monkeypatch.setattr(client.socket, 'socket', lambda *a: sock)
    replies = iter([dict(status='send'), dict(status='failed',code=code,trace='private')])
    monkeypatch.setattr(client,'receive',lambda stream: next(replies))
    with pytest.raises(RuntimeError) as raised:
        client.invoke('job', '16', client.AGENT, {'prompt':'synthetic'}, roots=(tmp_path,), media_dir=tmp_path)
    assert str(raised.value).startswith('[AM114:'+faults.checked(code)+']')
    assert 'private' not in str(raised.value) and raised.value.__context__ is None
    assert sock.sendfile.call_count == 1


def test_child_failure_redacted_through_service(monkeypatch, capsys):
    from contextlib import nullcontext
    import struct
    import threading
    sock = MagicMock()
    sock.getsockopt.return_value = struct.pack('3i',123,111,111)
    sock.makefile.return_value = nullcontext(io.BytesIO(b'123'))
    jobs = SimpleNamespace(workers={111}, reserve=lambda uid,obj: 'task', key='llm')
    monkeypatch.setattr(service.socket, 'SO_PEERCRED', 17, raising=False)
    monkeypatch.setattr(client,'receive',lambda stream: dict(prompt='job',node='16',name=client.AGENT,size=3))
    sent = []
    monkeypatch.setattr(client,'send',lambda conn,data:sent.append(data))
    def fail(*args):
        raise subprocess.CalledProcessError(faults.CODES['auth'][0], 'private')
    monkeypatch.setattr(service, 'execute', fail)
    service.serve(sock, jobs, threading.BoundedSemaphore(1))
    assert sent == [{'status':'send'}, {'status':'failed','code':'auth'}]
    assert 'unconfirmed job 16 auth' in capsys.readouterr().out
    sock.close.assert_called_once()


def test_prompt_text_and_private_paths():
    for item in ['画面 / 声音', '风格 / lighting', '前景/背景', r'x https://invalid/a \alpha', '分镜 / 节奏 / 对白']:
        assert client.wire.text(item) == item
    for item in ['/home/other', '画面 /etc/config', 'path=/private/data', 'x ../test']:
        with pytest.raises(ValueError):
            client.wire.text(item)


EDIT = 'Seedance identified your task as video editing based on your prompt. Issues: [0] `duration` must be -1.'


@pytest.mark.parametrize('message,code', [(EDIT, 'editduration'), (EDIT.upper(), 'editduration'),
        (EDIT.replace('-1', '-15'), 'request'), (EDIT.replace('duration', 'ratio'), 'request'),
        ('`duration` must be -1.', 'request'), (None, 'request'), ([], 'request')])
def test_seedance_structured_rejection_before_and_after_acceptance(message, code):
    from deploy import provider_runtime as runtime
    task = dict(status='failed', error=dict(code='InvalidParameter.TaskTypeConstraint', message=message), note='private')
    video = SimpleNamespace(describe_task_error=lambda data: 'fallback')
    runtime.seedance_errors(video)
    with pytest.raises(faults.Failure) as failure:
        video.describe_task_error(task)
    assert failure.value.code == code and failure.value.__context__ is None
    assert 'private' not in str(failure.value)
    api_error = type('VideoAPIError', (Exception,), {'__module__': '_am114_provider.api.client',
                                                    'payload': task, 'status_code': 400})
    assert faults.classify(api_error('private')) == code
    api_error.status_code = 401
    assert faults.classify(api_error('private')) == 'auth'
    assert faults.classify(RuntimeError(EDIT)) == 'unknown'
    for unrelated in [None, {}, dict(error=EDIT), dict(error=dict(code='Other', message=EDIT))]:
        assert video.describe_task_error(unrelated) == 'fallback'


def test_seedance_edit_constraints_do_not_change_auto_or_reference(tmp_path):
    methods = client.methods
    fields = {'omni_reference_task_type': (['edit', 'auto', 'reference', 'extend'],), 'duration': (['-1', '5'],)}
    cls = SimpleNamespace(INPUT_TYPES=lambda: {'required': fields})
    for mode in ('edit', 'auto', 'reference', 'extend'):
        for duration in ('-1', '5'):
            params = dict(omni_reference_task_type=mode, duration=duration)
            assert methods.clean_inputs(cls, ' '.join(fields), params, tmp_path, name=methods.OMNI) == params


def test_seedance_duration_projects_to_pool_and_canvas(tmp_path):
    import uuid
    from deploy import canvas_114, pool_dispatch, provider_worker
    from monitor.source import Source
    job = str(uuid.uuid4())
    name = client.methods.OMNI
    schema = {'required': {'duration': (['-1', '5'], {'default': '-1'})}}
    cls = SimpleNamespace(INPUT_TYPES=lambda: schema)
    widget = provider_worker.public_schema(cls, name)['required']['duration']
    assert widget[0] == ['-1', '5'] and widget[1]['default'] == '-1' and 'reference' in widget[1]['tooltip']
    assert 'tooltip' not in schema['required']['duration'][1]
    event = dict(node_id='4', node_type=name, exception_message=faults.public_message('editduration'), traceback=['private'])
    receipt = canvas_114.history_status({'status': dict(status_str='error', messages=[['execution_error', event]])})
    assert receipt['error_code'] == 'editduration' and receipt['node_type'] == name
    row = dict(status='failed', prompt_id=job, ingress_port=443, request_source='web', history_check=False,
               diagnostic_error=pool_dispatch.diagnostics(job, receipt))
    Source(tmp_path/'unused.sqlite3').diagnose_rows([row])
    for data in (row['diagnostic'], canvas_tracking.failure_fields(receipt)):
        assert data['reason_code'] == 'workflow_parameters' and data['node_id'] == '4'
        assert 'duration=-1' in data['summary'] and 'reference' in data['suggestion']
        assert 'private' not in str(data)


def test_wan_duration_block_before_park_and_safe_replay(tmp_path, monkeypatch):
    from deploy import pool_calls, pool_dispatch, canvas_114
    import json
    import uuid
    job = str(uuid.uuid4())
    name = 'Wan 3.0 API Reference To Video'
    plan = pool_calls.Plan(job, tmp_path, {'1': {'class_type': name}})
    import av
    path = tmp_path / 'private.mp4'
    with av.open(str(path), 'w', format='mp4') as media:
        track = media.add_stream('mpeg4', rate=24)
        track.width = track.height = 32
        frame = av.VideoFrame(32, 32, format='yuv420p')
        for plane in frame.planes:
            plane.update(bytes(plane.buffer_size))
        for i in range(358):
            frame.pts = i
            media.mux(track.encode(frame))
        media.mux(track.encode())
    class VideoFromFile:
        __start_time = __duration = 0
        __crop = None
        def get_stream_source(self):
            return str(path)
    monkeypatch.setattr(client.wire, 'video_type', lambda: VideoFromFile)
    video = VideoFromFile()
    params = dict(reference_video_1=video, duration=16, prompt='private')
    with pytest.raises(RuntimeError) as caught:
        plan.invoke(job, '1', name, params, roots=(tmp_path,), media_dir=tmp_path)
    message = str(caught.value)
    assert '14.917' in message and '30.917' in message and 'duration' in message and '15' in message
    assert 'private' not in message and '避免重复提交' not in message
    assert not plan.pending and not list(plan.files.glob('*.sent'))
    error = dict(node_id='1', node_type=name, exception_message=message)
    event = {'status': dict(status_str='error', messages=[['execution_error', error]])}
    plan.project_error(error)
    receipt = canvas_114.history_status(event)
    assert receipt['error_code'] == 'wantotal'
    evidence = json.loads(pool_dispatch.diagnostics(job, receipt)[8:])
    assert evidence['details'] == {'actual': 14917, 'limit': 30000, 'output': 16}
    assert 'private' not in str(evidence)
    info = canvas_tracking.failure_fields(evidence)
    assert info['reason_code'] == 'workflow_parameters'
    assert '14.917' in info['summary'] and '15' in info['suggestion']


def test_failure_action_matches_submission_evidence():
    assert '避免重复提交' not in faults.public_message('noaudio')
    assert '避免重复提交' in faults.public_message('unknown')
    assert '外部服务没有返回' not in faults.public_message('unknown')
    assert '避免重复提交' in faults.public_message('timeout')
    assert '避免重复提交' in faults.public_message('result')

@pytest.mark.parametrize('name,inputs,code', [
    ('Comfyui-Kling-Wrapper Kling 4.5 Reference2Video', dict(prompt='@image_2', image_1=1), 'klingrefs'),
    ('Comfyui-Kling-Wrapper Kling 4.5 Reference2Video', dict(prompt='@image_1', image_1=1), None),
    ('ComfyUI-Seedance 2.5 Omni-to-Video', dict(omni_reference_task_type='edit', duration='5'), 'seededit'),
    ('ComfyUI-Seedance 2.5 Omni-to-Video', dict(omni_reference_task_type='auto', duration='5'), None),
    ('ComfyUI-Seedance 2.5 Omni-to-Video', dict(omni_reference_task_type='extend', ratio='16:9'), 'seededit'),
    ('ComfyUI-Seedance 2.5 Omni-to-Video', dict(omni_reference_task_type='extend', ratio='adaptive', duration=5), None),
    ('HappyWan Preview Reference To Video', dict(image_01=SimpleNamespace(shape=(2,512,512,3))), 'refimages'),
    ('ComfyUI-LLM Qwen Agent', dict(prompt='   '), 'agentprompt'),
    ('ComfyUI-GPT-image Edit', dict(n=0), 'imagecount'),
    ('HappyWan Preview Reference To Video', dict(reference_task_type='edit', ratio='adaptive', duration=4), 'happyedit'),
    ('Wan 3.0 API Reference To Video', dict(prompt='x'*20001), 'promptlimit'),
    ('Wan 3.0 API Reference To Video', dict(reference_images=SimpleNamespace(shape=(11,512,512,3))), 'refimages'),
])
def test_resolved_business_inputs(name, inputs, code):
    result = faults.preflight(name, inputs, {})
    assert (result[0] if result else None) == code
    if code:
        assert faults.disposition(code) == ('validation','not_submitted','correct_input')


@pytest.mark.parametrize('length,output,code', [(14,16,None), (14.00001,16,'wantotal'), (15,15,None),
                                               (15.001,-1,'refvideo'), (14.917,-1,None), (None,16,None)])
def test_validation_boundaries(length, output, code):
    v = object()
    result = faults.preflight('Wan 3.0 API Reference To Video', dict(reference_video_1=v,duration=output), {id(v):length})
    assert (result[0] if result else None) == code


def test_unconfirmed_replay_cannot_be_changed_to_validation(tmp_path):
    from deploy import pool_calls
    name = 'Wan 3.0 API Reference To Video'
    previous = dict(calls={'1':name}, errors={'1':'unknown'}, cache=[], round=1)
    plan = pool_calls.Plan('job',tmp_path,{'1':dict(class_type=name)},previous)
    with pytest.raises(RuntimeError,match='unknown'):
        plan.invoke('job','1',name,dict(prompt='x'*20001),roots=(),media_dir=tmp_path)
    event = dict(node_id='1',node_type=name,exception_message='[AM114:wantotal] private')
    assert plan.project_error(event)=='unconfirmed'
    assert 'private' not in str(event) and not plan.pending
    assert faults.disposition('unconfirmed')[1]=='unknown'


def test_ambiguous_creation_and_mapped_failure(tmp_path):
    from deploy import pool_calls
    from monitor import canvas_tracking, reports
    assert faults.disposition('arkcreate') == ('request','unknown','check_order')
    assert '避免重复提交' in faults.public_message('arkcreate')
    assert '避免重复提交' in canvas_tracking.failure_fields(dict(error_code='arkcreate'))['suggestion']
    assert reports.failure_context('arkcreate')[1]=='受理状态不明'
    for code in faults.LOCAL:
        assert code in canvas_tracking.FAILURES
        assert reports.failure_context(code)[1]=='本次节点调用未提交'
    plan = pool_calls.Plan('job', tmp_path, {'irrelevant key':{}, '1':{}})
    plan.remember(pool_calls.call_id('1',2,0), 'mapped', 'timeout')
    assert plan.project_error(dict(node_id='1',node_type='mapped'))=='timeout'
