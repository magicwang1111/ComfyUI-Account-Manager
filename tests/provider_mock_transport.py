"""Offline acceptance fixture. Mount as /synthetic/sitecustomize.py in a networkless test jail only."""
import base64
import io
import json
import os
import shutil
import tempfile
import wave


def install():
    import httpx
    import requests
    from PIL import Image
    import provider_runtime as runtime
    import provider_video

    calls = []
    pic = io.BytesIO()
    Image.new('RGB',(64,64),'blue').save(pic,'PNG')
    encoded = base64.b64encode(pic.getvalue()).decode('ascii')

    video_url = 'https://result.example.invalid/sample.mp4'
    def respond(req):
        calls.append(req.url.host)
        path = req.url.path
        if path.startswith('/gemini/v1beta/models/gemini-4-'):
            return httpx.Response(200,json={'candidates':[{'content':{'parts':[{'text':'ok'}]}}]})
        if path == '/v1/responses':
            return httpx.Response(200,json={'id':'resp_114','object':'response','created_at':1,'status':'completed',
                'model':'gpt-5.4-mini','tools':[],'tool_choice':'auto','parallel_tool_calls':False,
                'output':[{'id':'msg_114','type':'message','role':'assistant','status':'completed',
                           'content':[{'type':'output_text','annotations':[],'text':'ok'}]}]})
        if path == '/compatible-mode/v1/images/generations':
            return httpx.Response(200,json={'data':[{'b64_json':encoded}]})
        if path.endswith('/chat/completions') and not json.loads(req.content).get('stream') and 'x1' in req.content.decode():
            return httpx.Response(200,json={'choices':[{'message':{'content':'[]'}}]})
        if req.url.host in ('ark.cn-beijing.volcengineapi.com', 'ark.cn-beijing.volces.com', 'operator.las.cn-shanghai.volces.com') and path != '/api/v3/images/generations':
            action = req.url.params.get('Action')
            if action:
                return httpx.Response(200,json={'Result':{'Id':'group-example' if action=='CreateAssetGroup' else 'asset-example',
                                                          'Status':'Active','AssetType':'Image'}})
            if req.method == 'POST' and path.endswith('/contents/generations/tasks'):
                payload = json.loads(req.content)
                if (payload.get('omni_reference_task_type') == 'auto' and payload.get('duration') == 7 and
                        any(row.get('text') == 'synthetic edit constraint' for row in payload['content'])):
                    return httpx.Response(200, json={'id': 'cgt-synthetic-edit'})
            if path.endswith('/tasks/cgt-synthetic-edit'):
                return httpx.Response(200, json={'status':'failed', 'error':{
                    'code':'InvalidParameter.TaskTypeConstraint',
                    'message':'Synthetic private data. Video editing. Issues: [0] `duration` must be -1.'}})
            return httpx.Response(200,json={'id':'cgt-synthetic','status':'succeeded','content':{'video_url':video_url}})
        if req.url.host.endswith('.klingai.com') or path.startswith('/v1/kling/'):
            row = dict(id='synthetic',task_id='synthetic',status='succeeded',task_status='succeed',
                       task_result={'videos':[{'url':video_url,'id':'video'}]},
                       outputs=[dict(url=video_url,type='video',id='video')])
            return httpx.Response(200,json={'code':0,'data':[row] if path=='/tasks' else row})
        if path.endswith('/chat/completions') and req.url.host == runtime.DASH:
            return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"synthetic"}}]}\n\ndata: [DONE]\n')
        if path == '/compatible-mode/v1/responses' and req.url.host == runtime.DASH:
            text = '【第1段提示词】\n第一段\n【第2段提示词】\n第二段\n【剪辑说明】\n合成'
            return httpx.Response(200, json={'id':'resp_synthetic', 'status':'completed', 'object':'response',
                'output_text':text, 'output':[{'type':'message','role':'assistant','status':'completed',
                                             'content':[{'type':'output_text','text':text}]}]})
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
        if not request.url.startswith('https://api.minimaxi.com/'):
            calls.append(request.method)
            resp = requests.Response()
            resp.status_code = 200
            resp._content = json.dumps({'output':{'task_id':'00000000-0000-4000-8000-000000000009','task_status':'SUCCEEDED',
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

    async def download(url, root, hosts):
        if url != video_url:
            raise ValueError('Expected synthetic video')
        with open('/sample.mp4', 'rb') as source, tempfile.NamedTemporaryFile(
                dir=root, suffix='.mp4', delete=False) as stream:
            shutil.copyfileobj(source, stream)
            return stream.name

    os.environ['AM114_VIDEO_HOSTS'] = 'result.example.invalid'
    provider_video.download_result = download
    httpx.AsyncClient._init_transport = httpx.Client._init_transport = mock_transport
    requests.Session.send = tts
    return calls


if __name__ == 'sitecustomize' and os.getenv('AM114_ACCEPTANCE') == '1':
    try:
        install()
    except Exception:
        raise SystemExit('Offline synthetic provider initialization failed')
