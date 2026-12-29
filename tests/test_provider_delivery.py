import pytest
from deploy import provider_worker, provider_runtime, provider_faults


def test_no_audio_stops_before_provider(monkeypatch, tmp_path):
    import av
    from deploy import provider_methods as methods
    path = tmp_path / 'silent.mp4'
    with av.open(str(path), 'w') as output:
        track = output.add_stream('mpeg4', rate=10)
        track.width = track.height = 64
        frame = av.VideoFrame(64, 64, 'yuv420p')
        for packet in track.encode(frame) + track.encode():
            output.mux(packet)

    class Video:
        def get_stream_source(self):
            return str(path)

    class ASR:
        @staticmethod
        def INPUT_TYPES():
            return {'required': {'video': ('VIDEO',)}}

    monkeypatch.setattr(methods, 'video_type', lambda: Video)
    with pytest.raises(provider_faults.Failure) as error:
        methods.clean_inputs(ASR, 'video', {'video': Video()}, tmp_path, name='ComfyUI-LLM Bailian ASR')
    assert error.value.code == 'noaudio'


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


def test_no_speech_is_distinct_from_general_failure():
    with pytest.raises(provider_runtime.NoSpeech):
        provider_runtime.asr_status(dict(task_status='FAILED', results=[dict(code='SUCCESS_WITH_NO_VALID_FRAGMENT')]))
    assert provider_runtime.asr_status(dict(task_status='FAILED', code='CLIENT_ERROR')) is None
