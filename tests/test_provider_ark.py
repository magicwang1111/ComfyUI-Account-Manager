import json
from types import SimpleNamespace
import pytest
from deploy import provider_service as service, provider_faults as faults, canvas_114
from monitor import canvas_tracking


@pytest.mark.parametrize('status,code,message,expected',[
    (400,'InvalidParameter.TaskTypeMismatch','private','arkmode'),
    (422,'InvalidParameter.TaskTypeConstraint','ratio must be adaptive','arkratio'),
    (200,'InvalidParameter.TaskTypeConstraint','Video editing: duration must be -1','editduration'),
    (400,'InputImageSensitiveContentDetected','private','arkreview'),
    (400,'InvalidParameter','content[2] image format','arkparam'),
    (400,'BadRequest','private','arkcreate')])
def test_safe_ark_failure(tmp_path,status,code,message,expected):
    payload={'error':{'code':code,'message':message+' https://private.invalid/?token=secret'},'request_id':'20261230000123'}
    class Client:
        def request(self, method, path):
            if status==200:
                return dict(payload,status='failed')
            exc=RuntimeError('private')
            exc.payload=payload
            exc.status_code=status
            raise exc
    native=SimpleNamespace(Client=Client,_collect_seedance_25_reference_content=lambda x:x)
    with (tmp_path/'audit').open('wb') as fd:
        service.observe_ark(native,fd.fileno())
        with pytest.raises(faults.Failure) as caught:
            Client().request('POST' if status!=200 else 'GET','/private')
    data=(tmp_path/'audit').read_text()
    assert 'private' not in data and 'secret' not in data
    assert json.loads(data)['request_id']==payload['request_id']
    assert caught.value.code==expected
    event=dict(node_id='4',node_type=service.OMNI,exception_message=faults.public_message(expected))
    receipt=canvas_114.history_status({'status':dict(status_str='error',messages=[['execution_error',event]])})
    assert canvas_tracking.failure_fields(receipt)['error_code']==expected


def test_usage_without_url():
    out=service.ark_event('poll',200,{'status':'succeeded','content':{'video_url':'private'},'usage':{'total_tokens':12}})
    assert out==dict(stage='poll',http=200,status='succeeded',total_tokens=12)
