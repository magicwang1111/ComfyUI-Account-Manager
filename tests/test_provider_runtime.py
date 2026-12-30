"""Offline tests. CLI runs only in the disposable provider jail with reviewed source.
All external transports are replaced before the plugin modules are imported.
"""
import base64
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import wave
from unittest.mock import patch

import httpx

if __name__ == '__main__':
    import provider_runtime as runtime
else:
    from deploy import provider_bailian, provider_runtime as runtime


class RuntimeTests(unittest.TestCase):
    def test_standalone_services_without_bailian(self):
        # Production starts a new interpreter per call, with deploy files at its root.
        script = """
import sys
sys.modules['provider_bailian'] = None
import provider_runtime as runtime
import provider_readiness
for plugin in runtime.PLUGINS:
    if plugin in (runtime.LLM, runtime.WAN):
        try:
            runtime.model_studio_host(plugin, None)
        except ModuleNotFoundError as exc:
            assert exc.name == 'provider_bailian'
        else:
            raise AssertionError('Missing Model Studio module was ignored')
    else:
        assert runtime.model_studio_host(plugin, None) == runtime.DASH
"""
        subprocess.run([sys.executable, '-B', '-s', '-c', script],
                       cwd=Path(runtime.__file__).parent, check=True)

    def test_installed_probe_compatibility(self):
        self.assertIs(runtime.provider_bailian, provider_bailian)
        with self.assertRaises(AttributeError):
            getattr(runtime, 'unknown_provider')

    def test_model_studio_config_is_provider_specific(self):
        llm = 'ws-llm.cn-beijing.maas.aliyuncs.com'
        wan = 'ws-wan.cn-beijing.maas.aliyuncs.com'
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / 'config.json'
            config.write_text(json.dumps({'BAILIAN_BASE_URL': llm, 'bailian_base_url': wan}))
            self.assertEqual(runtime.model_studio_host(runtime.LLM, config), llm)
            self.assertEqual(runtime.model_studio_host(runtime.WAN, config), wan)
            config.write_text('{"bailian_base_url":"http://example.invalid"}')
            with self.assertRaises(ValueError):
                runtime.model_studio_host(runtime.WAN, config)
            self.assertEqual(runtime.model_studio_host(runtime.SEED, config), runtime.DASH)

    def test_workspace_origin(self):
        name = 'ws-synthetic.cn-beijing.maas.aliyuncs.com'
        base = 'https://' + name
        for path in ('', '/api/v1', '/compatible-mode/v1/'):
            self.assertEqual(provider_bailian.host(base+path), name)
        for url in (base+'/another', base+'@', 'http://'+name, base+':8443', '127.0.0.1'):
            with self.assertRaises(ValueError):
                provider_bailian.host(url)
        for plugin, method, path in [(runtime.LLM,'POST','/compatible-mode/v1/responses'),
                (runtime.LLM,'GET','/api/v1/uploads?action=getPolicy'),
                (runtime.WAN,'POST','/api/v1/services/aigc/video-generation/video-synthesis'),
                (runtime.WAN,'GET','/api/v1/tasks/ok')]:
            req = httpx.Request(method, base+path)
            runtime.target(plugin,req,dash=name)
            runtime.target(plugin,req,dash='another.cn-beijing.maas.aliyuncs.com')

    def test_allowlist(self):
        good = 'https://ark.cn-beijing.volces.com/api/v3/images/generations'
        runtime.target(runtime.DREAM, httpx.Request('POST', good))
        for method, url in [('GET',good), ('POST',good+'?key=x'), ('POST',good.replace('https:', 'http:')),
                            ('POST',good.replace('ark.cn-beijing.volces.com','127.0.0.1')), ('POST',good.replace('.com/','.com:8443/')),
                            ('POST',good.replace('ark.', 'user@ark.')), ('POST','https://api.vapeur.ai/v1/responses')]:
            with self.assertRaises(ValueError):
                runtime.target(runtime.DREAM, httpx.Request(method, url))
        with self.assertRaises(ValueError):
            runtime.target(runtime.LLM,httpx.Request('POST','https://'+sorted(runtime.UPLOAD)[0]+'/',
                                                     headers={'Authorization':'synthetic'}))
        runtime.target(runtime.LLM,httpx.Request('GET','https://arbitrary.oss-cn-beijing.aliyuncs.com/data.json'))
        with self.assertRaises(ValueError):
            runtime.target(runtime.LLM,httpx.Request('GET','https://cdn.example.org/data.json',headers={'Authorization':'synthetic'}))

    def test_new_provider_origins(self):
        for plugin,path in [(runtime.GPT,'/v1/images/edits'),(runtime.DREAM,'/api/v3/images/generations'),
                (runtime.BANANA,'/v1beta/models/new:generateContent'),(runtime.LLM,'/v1/responses'),
                (runtime.SEED,'/api/v3/contents/generations/tasks'),(runtime.WAN,'/v1/videos/generations'),
                (runtime.KLING,'/image-to-video/kling-4.5-preview')]:
            runtime.target(plugin,httpx.Request('POST','https://new.provider.example.org'+path))
        self.assertEqual(provider_bailian.host('https://new.gateway.example.org'), 'new.gateway.example.org')

    def test_omni_upload(self):
        url = 'https://dashscope-file-mgr.oss-cn-beijing.aliyuncs.com'
        runtime.target(runtime.LLM, httpx.Request('POST',url))
        for req in [httpx.Request('GET',url), httpx.Request('POST',url+'/foreign'),
                    httpx.Request('POST',url,headers={'Authorization':'example'}),
                    httpx.Request('POST',url,headers={'x-api-key':'synthetic'})]:
            with self.assertRaises(ValueError):
                runtime.target(runtime.LLM,req)

    def test_provider_specific_outbound_requests(self):
        storage = 'synthetic.oss-cn-hangzhou.aliyuncs.com'
        signed = {'Authorization': 'OSS example:synthetic'}
        url = 'https://' + storage + '/media.png'
        for method in ('PUT', 'DELETE'):
            runtime.target(runtime.WAN, httpx.Request(method, url, headers=signed), storage)
        runtime.target(runtime.LLM, httpx.Request('POST', 'https://' + runtime.DASH + '/compatible-mode/v1/responses'))
        ark = 'https://ark.cn-beijing.volcengineapi.com/?Action=CreateAsset&Version=2024-01-01'
        runtime.target(runtime.SEED, httpx.Request('POST', ark))
        for plugin, method, target, headers in [
            (runtime.WAN, 'PUT', url, {}),
            (runtime.WAN, 'PUT', url, {'Authorization': 'Bearer synthetic'}),
            (runtime.WAN, 'GET', url, signed),
            (runtime.SEED, 'PUT', url.replace('https:', 'http:'), signed),
            (runtime.SEED, 'POST', 'https://tmpfiles.org/api/v1/upload', {}),
            (runtime.SEED, 'POST', ark + '&Action=CreateAsset', {}),
            (runtime.SEED, 'POST', ark.replace('CreateAsset', 'ListAssets'), {}),
            (runtime.KLING, 'POST', ark, {}),
        ]:
            with self.subTest(target=target, method=method), self.assertRaises(ValueError):
                runtime.target(plugin, httpx.Request(method, target, headers=headers), storage)

    def test_bad_registry(self):
        for plugin in ('/tmp', 'ComfyUI-Unknown', None):
            with self.assertRaisesRegex(ValueError, '^Provider registry unavailable$'):
                runtime.load_registry(plugin, '/tmp','/tmp')


def exercise_native(plugin, calls):
    """Exercise the actual plugin, including OSS upload, without a remote service."""
    import torch
    module = sys.modules[runtime.PACKAGE+'.nodes']
    def defaults(cls):
        return {name: info[1]['default'] if len(info)>1 and 'default' in info[1] else info[0][0]
                for name, info in cls.INPUT_TYPES()['required'].items()}
    frame = torch.zeros((1,512,512,3))
    if plugin == runtime.SEED:
        group = module.SeedanceCreateAssetGroupNode
        group_id, project, *_ = group().create(**defaults(group))['result']
        assert group_id == 'group-example'
        upload = module.SeedanceUploadAssetNode
        params = defaults(upload)
        params.update(group_id=group_id,project_name=project,image=frame)
        uri = upload().upload(**params)['result'][0]
        assert uri == 'asset://asset-example'
        omni = module.Seedance25OmniNode
        params = defaults(omni)
        params.update(asset_01=uri,image_01=frame,prompt='synthetic')
        result = omni().generate(**params)['result']
        assert calls.count('ark.cn-beijing.volcengineapi.com') == 4
        assert 'synthetic.oss-cn-hangzhou.aliyuncs.com' in calls
    else:
        happy = module.HappyWanReferenceToVideo
        params = defaults(happy)
        params.update(image_01=frame,prompt='synthetic')
        result = happy().generate(**params)
        assert 'PUT' in calls and 'DELETE' in calls
    assert result[0] == 'https://result.example.invalid/sample.mp4'
    print('Passed native',plugin,flush=True)


def sandbox(plugin):
    import requests
    import torch
    from PIL import Image
    from provider_methods import invoke, GROUP, UPLOAD, OMNI
    from provider_wire import video_type
    assert runtime.SOURCE == Path('/provider/plugin') and plugin in runtime.PLUGINS
    assert not os.getenv('CREDENTIALS_DIRECTORY')
    calls = []
    pic = io.BytesIO()
    Image.new('RGB',(64,64),'blue').save(pic,'PNG')
    encoded = base64.b64encode(pic.getvalue()).decode('ascii')

    video_url = 'https://result.example.invalid/sample.mp4'
    def respond(req):
        calls.append(req.url.host)
        path = req.url.path
        if plugin == runtime.SEED:
            action = req.url.params.get('Action')
            if action:
                return httpx.Response(200,json={'Result':{'Id':'group-example' if action=='CreateAssetGroup' else 'asset-example',
                                                          'Status':'Active','AssetType':'Image'}})
            return httpx.Response(200,json={'id':'synthetic','status':'succeeded','content':{'video_url':video_url}})
        if plugin == runtime.KLING:
            row = dict(id='synthetic',task_id='synthetic',status='succeeded',task_status='succeed',
                       task_result={'videos':[{'url':video_url,'id':'video'}]},
                       outputs=[dict(url=video_url,type='video',id='video')])
            return httpx.Response(200,json={'code':0,'data':[row] if path=='/tasks' else row})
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
        if plugin in runtime.VIDEO:
            calls.append(request.method)
            resp = requests.Response()
            resp.status_code = 200
            resp._content = json.dumps({'output':{'task_id':'synthetic','task_status':'SUCCEEDED',
                                                   'video_url':video_url}}).encode()
            return resp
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
        if plugin in runtime.VIDEO:
            from provider_methods import provider_video
            async def download(url,root,hosts):
                assert url==video_url and root==task and hosts is None
                return '/sample.mp4'
            provider_video.download_result = download
            os.environ['AM114_VIDEO_HOSTS'] = 'result.example.invalid'
            config.write_text(json.dumps(dict(api_key='synthetic',provider='bailian',bailian_api_key='example',asset_project_name='ailookora',
                access_key_id='demo',secret_access_key='demo',oss_access_key_id='demo',oss_access_key_secret='demo',
                oss_bucket='synthetic',oss_endpoint='oss-cn-hangzhou.aliyuncs.com',bailian_poll_interval=.01)))
        config.chmod(0o400)
        os.environ['AM114_TTS_VOICES'] = 'synthetic'
        registry = runtime.load_registry(plugin, credentials, task)
        assert registry
        if plugin in (runtime.WAN,runtime.SEED):
            exercise_native(plugin, calls)
        assert not any(name.startswith(runtime.PACKAGE+'.agent') for name in sys.modules)
        class Assets:
            def __init__(self):
                self.entries = {}

            def issue(self, kind, value):
                key = 'am114-' + kind + '-' + '1'*64
                self.entries[kind, key] = value
                return key

            def resolve(self, kind, key):
                return self.entries[kind, key]

        assets = Assets()
        order = {GROUP: 0, UPLOAD: 1, OMNI: 2}
        for name in sorted(registry, key=lambda n: order.get(n, 3)):
            cls = registry[name]
            params = {}
            for key, spec in cls.INPUT_TYPES()['required'].items():
                if spec[0] == 'IMAGE': params[key] = torch.zeros((1,512,512,3))
                elif spec[0] == 'VIDEO':
                    import shutil
                    shutil.copyfile('/sample.mp4',task/'sample.mp4')
                    params[key] = video_type()(str(task/'sample.mp4'))
                elif spec[0] == 'STRING': params[key] = 'synthetic'
                else: params[key] = spec[1]['default'] if len(spec)>1 and 'default' in spec[1] else spec[0][0]
            if plugin in runtime.VIDEO:
                image = torch.zeros((1,512,512,3))
                if name.startswith('Wan 3.0'): params['reference_images'] = image
                if name.startswith('HappyWan'): params['image_01'] = image
                if name.endswith('Image2Video') and '4.5' not in name: params.update(image=image,prompt='sample')
                if name.endswith('First-Frame-to-Video'): params['image'] = image
                if name.endswith('Multimodal-to-Video'): params['image_1'] = image
                if name in (GROUP, UPLOAD): params['project_name'] = 'ailookora'
                if name == GROUP: params['group_type'] = 'AIGC'
                if name == UPLOAD:
                    params.update(group_id=group_ref, image=image, asset_type='Image', source_url='', wait_for_active=True)
                if name == OMNI: params.update(image_01=image, asset_01=asset_ref)
            start = len(calls)
            print('Testing',name,flush=True)
            result = invoke(registry, name, params, task, assets=assets)
            if name == GROUP:
                group_ref = result[0]
                assert assets.resolve('group', group_ref) == 'group-example'
            elif name == UPLOAD:
                asset_ref = result[0]
                assert assets.resolve('asset', asset_ref) == 'asset://asset-example'
                assert result[1] == group_ref
            if plugin in runtime.VIDEO:
                assert len(calls)>start and result
                assert not any(x in str(result) for x in ('group-example', 'asset-example', 'https://', 'asset://'))
                if name not in (GROUP, UPLOAD): assert result[0] == '/sample.mp4'
                continue
            assert len(calls)-start == (5 if name.endswith(' ASR') else 1)
            assert result
            if len(result)>1:
                assert result[-1] == '{}'
        with unittest.TestCase().assertRaises(ValueError):
            runtime.load_registry(plugin, credentials, task)
        print('Passed',plugin,len(registry),flush=True)


if __name__ == '__main__':
    sandbox(sys.argv[1])
