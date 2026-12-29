"""Offline tests. CLI runs only in the disposable provider jail with reviewed source.
All external transports are replaced before the plugin modules are imported.
"""
import base64
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import wave
from unittest.mock import patch

import httpx

if __name__ == '__main__':
    import provider_runtime as runtime
else:
    from deploy import provider_runtime as runtime


class RuntimeTests(unittest.TestCase):
    def test_allowlist(self):
        good = 'https://ark.cn-beijing.volces.com/api/v3/images/generations'
        runtime.target(runtime.DREAM, httpx.Request('POST', good))
        for method, url in [('GET',good), ('POST',good+'?key=x'), ('POST',good.replace('https:', 'http:')),
                            ('POST',good.replace('.com/','.com.example.invalid/')), ('POST',good.replace('.com/','.com:8443/')),
                            ('POST',good.replace('ark.', 'user@ark.')), ('POST','https://api.vapeur.ai/v1/responses')]:
            with self.assertRaises(ValueError):
                runtime.target(runtime.DREAM, httpx.Request(method, url))
        with self.assertRaises(ValueError):
            runtime.target(runtime.LLM,httpx.Request('POST','https://'+sorted(runtime.UPLOAD)[0]+'/',
                                                     headers={'Authorization':'synthetic'}))
        with self.assertRaises(ValueError):
            runtime.target(runtime.LLM,httpx.Request('GET','https://arbitrary.oss-cn-beijing.aliyuncs.com/data.json'))

    def test_bad_registry(self):
        for plugin in ('/tmp', 'ComfyUI-Unknown', None):
            with self.assertRaisesRegex(ValueError, '^Provider registry unavailable$'):
                runtime.load_registry(plugin, '/tmp','/tmp')


def sandbox(plugin):
    import requests
    import torch
    from PIL import Image
    from provider_methods import invoke
    from provider_wire import video_type
    assert runtime.SOURCE == Path('/provider/plugin') and plugin in runtime.PLUGINS
    assert not os.getenv('CREDENTIALS_DIRECTORY')
    calls = []
    pic = io.BytesIO()
    Image.new('RGB',(64,64),'blue').save(pic,'PNG')
    encoded = base64.b64encode(pic.getvalue()).decode('ascii')

    def respond(req):
        calls.append(req.url.host)
        path = req.url.path
        if path.endswith('/chat/completions') and req.url.host == runtime.DASH:
            return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"synthetic"}}]}\n\ndata: [DONE]\n')
        if path.startswith('/qwen/'):
            return httpx.Response(200,json={'output':{'choices':[{'message':{'content':'synthetic'}}]}})
        if path == '/api/v1/uploads':
            data = dict.fromkeys(['upload_dir','oss_access_key_id','signature','policy','x_oss_object_acl',
                                  'x_oss_forbid_overwrite'], 'synthetic')
            data['upload_host'] = 'https://' + sorted(runtime.UPLOAD)[0]
            return httpx.Response(200,json={'data':data})
        if path.startswith('/api/v1/tasks/'):
            return httpx.Response(200,json={'output':{'task_status':'SUCCEEDED','results':[
                {'transcription_url':'https://'+sorted(runtime.RESULT)[0]+'/response.json'}]}})
        return httpx.Response(200,json={'choices':[{'message':{'content':'synthetic'}}],
            'content':[{'type':'text','text':'synthetic'}], 'data':[{'b64_json':encoded}],
            'output':{'task_id':'sample'} if path.endswith('/transcription') else
                     [{'type':'message','content':[{'type':'output_text','text':'synthetic'}]}],
            'transcripts':[{'text':'synthetic'}],
            'candidates':[{'content':{'parts':[{'text':'synthetic'},{'inlineData':{'mimeType':'image/png','data':encoded}}]}}]})

    def tts(session, request, **kwargs):
        assert not session.trust_env and kwargs['allow_redirects'] is False and kwargs['verify'] is True
        calls.append('synthesis')
        data = io.BytesIO()
        with wave.open(data, 'wb') as stream:
            stream.setparams((1,2,32000,0,'NONE',''))
            stream.writeframes(bytes(64000))
        result = requests.Response()
        result.status_code = 200
        result._content = json.dumps({'base_resp':{'status_code':0},'data':{'audio':data.getvalue().hex()}}).encode()
        return result

    def mock_transport(self, **kwargs):
        assert self.trust_env is False and kwargs['verify'] is True
        return httpx.MockTransport(respond)

    with tempfile.TemporaryDirectory(dir='/tmp') as scratch, tempfile.TemporaryDirectory(dir='/tmp') as credentials, \
         patch.object(httpx.AsyncClient, '_init_transport',mock_transport), \
         patch.object(httpx.Client, '_init_transport',mock_transport), patch.object(requests.Session, 'send',tts):
        task = Path(scratch)
        config = Path(credentials)/'config.local.json'
        config.write_text(json.dumps(dict.fromkeys(('api_key','VAPEUR_API_KEY','BAILIAN_API_KEY',
                                                 'vapeur_api_key','aihubmix_api_key'),'synthetic')))
        config.chmod(0o400)
        os.environ['AM114_TTS_VOICES'] = 'synthetic'
        registry = runtime.load_registry(plugin, credentials, task)
        assert registry
        assert not any(name.startswith(runtime.PACKAGE+'.agent') for name in sys.modules)
        for name, cls in registry.items():
            params = {}
            for key, spec in cls.INPUT_TYPES()['required'].items():
                if spec[0] == 'IMAGE': params[key] = torch.zeros((1,64,64,3))
                elif spec[0] == 'VIDEO':
                    import shutil
                    shutil.copyfile('/sample.mp4',task/'sample.mp4')
                    params[key] = video_type()(str(task/'sample.mp4'))
                elif spec[0] == 'STRING': params[key] = 'synthetic'
                else: params[key] = spec[1]['default']
            start = len(calls)
            print('Testing',name,flush=True)
            result = invoke(registry, name, params, task)
            assert len(calls)-start == (5 if name.endswith(' ASR') else 1)
            assert result
            if len(result)>1:
                assert result[-1] == '{}'
        with unittest.TestCase().assertRaises(ValueError):
            runtime.load_registry(plugin, credentials, task)
        print('Passed',plugin,len(registry),flush=True)


if __name__ == '__main__':
    sandbox(sys.argv[1])
