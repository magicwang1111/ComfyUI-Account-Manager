import pytest
from deploy import provider_worker, provider_runtime, provider_faults


def test_headers():
    assert provider_worker.segment_text('**【第一段提示词】**：a\r\n【第2段提示词】: b\r\n【剪辑说明】：c') == (
        '【第一段提示词】\na\n【第2段提示词】\nb\n【剪辑说明】\nc')


def test_asr_result():
    host = 'dashscope-a717.oss-accelerate.aliyuncs.com'
    assert provider_runtime.asr_result('https://'+host+'/transcript.json?signature=test').host == host
    for value in (None, 'http://'+host+'/x.json', 'https://'+host+'.example.org/x.json',
                  'https://'+host+':444/x.json', 'https://user@'+host+'/x.json', 'https://'+host+'/x.mp4'):
        with pytest.raises(provider_faults.Failure):
            provider_runtime.asr_result(value)
