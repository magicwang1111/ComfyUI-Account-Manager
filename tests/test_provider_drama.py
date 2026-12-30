"""Synthetic Qwen tests. CLI requires the networkless jail and synthetic sitecustomize."""
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import torch

if __name__ == '__main__':
    import provider_drama as drama
else:
    from deploy import provider_drama as drama

PACKAGE = '_am114_provider'
DOUBLE = '【第1段提示词】\n第一段\n【第2段提示词】\n第二段\n【剪辑说明】\n合成'


def params():
    return dict(prompt='只输出一段完整提示词。', agent_model='qwen4-max', skill_override='短剧原创剧本',
                image_model='gpt-image-2', thinking_level='medium', output_dir='ComfyUI-LLM-Agent',
                max_agent_turns=20, publish_to_oss=False, video_fps=0,
                **{key:torch.full((1,8,8,3), i/8) for i,key in reversed(list(enumerate(drama.IMAGES[:6])))})


class DramaTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.params = params()
        self.config = dict(base_url=drama.DASH,api_key='mock-placeholder')
        self.skills = Mock()
        self.skills.build_skill_prompt.return_value = '本地技能文本'
        self.segments = Mock()
        self.media = Mock(analyze_media=AsyncMock(return_value=('观察结果', {})))
        modules = {'llm':SimpleNamespace(encode_single_image=lambda x:str(int(x[0,0,0,0]*8))),
                   'bailian':SimpleNamespace(resolve_bailian_config=lambda:self.config),
                   'skills_runtime':SimpleNamespace(route_with_rules=lambda *a, **kw:SimpleNamespace(skill_name='')),
                   'skill_prompt_nodes':self.skills, 'segment_nodes':self.segments, 'qwen_media':self.media}
        module_patch = patch.dict(sys.modules, {PACKAGE+'.'+k:v for k,v in modules.items()})
        module_patch.start()
        self.addCleanup(module_patch.stop)
        http_patch = patch.object(drama.httpx,'Client')
        self.client = http_patch.start().return_value.__enter__.return_value
        self.addCleanup(http_patch.stop)
        self.reply('完整内容')

    def reply(self, output, status='completed'):
        self.client.post.return_value.raise_for_status.return_value.json.return_value = {
            'status':status, 'output':[{'type':'message','content':[{'type':'output_text','text':output}]}]}

    def run_node(self, **updates):
        return drama.invoke(PACKAGE, dict(self.params,**updates), self.root)

    def test_original(self):
        image, output, videos = self.run_node()
        self.assertEqual(tuple(image.shape), (1,1,1,3))
        self.assertEqual((output,videos), ('完整内容',[]))
        self.skills.SkillRegistry.return_value.get.assert_called_once_with(drama.ORIGINAL)
        self.media.stage_media.assert_not_called()
        self.client.post.assert_called_once()
        args = self.client.post.call_args
        self.assertEqual(args.args, (drama.DASH+'/compatible-mode/v1/responses',))
        body = args.kwargs['json']
        self.assertFalse(body['store'])
        self.assertNotIn('tools', body)
        self.assertEqual(body['instructions'], '本地技能文本')
        self.assertEqual(body['reasoning'], {'effort':'high'})
        items = body['input'][0]['content']
        self.assertEqual([i['image_url'] for i in items[:-1]], ['data:image/png;base64,'+str(i) for i in range(6)])
        self.assertEqual(items[-1]['text'], self.params['prompt'])

    def test_remake(self):
        self.reply(DOUBLE)
        source = self.root/'clip.mp4'
        source.write_bytes(b'synthetic')
        video = SimpleNamespace(get_stream_source=lambda:str(source))
        with patch.object(drama,'video_type',return_value=type(video)):
            output = self.run_node(skill_override='短剧复刻（视频转提示词）', video=video,
                                   video_fps=2.5, prompt='分两段写。\n'+DOUBLE)
        self.assertEqual(output[1], DOUBLE)
        self.skills.SkillRegistry.return_value.get.assert_called_once_with(drama.REMAKE)
        self.media.stage_media.assert_called_once_with(self.root, video, '', None, 2.5)
        self.media.analyze_media.assert_awaited_once()
        self.assertIn('观察结果', self.client.post.call_args.kwargs['json']['input'][0]['content'][6]['text'])

        self.assertEqual(self.client.post.call_args.kwargs['json']['max_output_tokens'], 32768)
        self.segments.validate_segment_delivery.assert_not_called()

    def test_dynamic(self):
        for key in drama.IMAGES[:6]:
            self.params.pop(key)
        for n in (0,1,4,16):
            self.run_node(**{key:torch.zeros((1,8,8,3)) for key in drama.IMAGES[:n]})
            payload = self.client.post.call_args.kwargs['json']
            self.assertEqual(len(payload['input'][0]['content']), n+1)
            self.assertEqual(payload['max_output_tokens'], 8192)
        self.reply(DOUBLE)
        self.run_node(skill_override='自动选择', prompt=DOUBLE, images=torch.zeros((4,8,8,3)))
        self.assertEqual(self.client.post.call_args.kwargs['json']['max_output_tokens'], 32768)
        self.segments.validate_segment_delivery.assert_not_called()

    def test_acceptance_only(self):
        with patch.dict('os.environ', AM114_ACCEPTANCE='1'):
            self.client.post.side_effect = RuntimeError('fixture')
            with self.assertRaisesRegex(RuntimeError,'fixture'):
                self.run_node()

    def test_workflow_choices(self):
        for model in ('qwen4-max', 'qwen3.8-max', 'qwen3.8-flash'):
            self.run_node(agent_model=model, skill_override='world-buyer', output_dir='legacy',
                          publish_to_oss=True, images=torch.zeros(2,8,8,3), prompt='衣服'*40000)
            body = self.client.post.call_args.kwargs['json']
            self.assertEqual(body['model'],model)
            self.assertEqual(len(body['input'][0]['content']),9)
            self.skills.SkillRegistry.return_value.get.assert_called_with('world-buyer')
        self.run_node(skill_override='短剧复刻', prompt='')
        self.run_node(skill_override='auto', prompt='hello')
        self.assertIn('Follow the user', self.client.post.call_args.kwargs['json']['instructions'])

    def test_audio(self):
        audio = dict(waveform=torch.zeros(1,1,480), sample_rate=24000)
        self.run_node(audio=audio)
        self.media.stage_media.assert_called_once_with(self.root, None, '', audio, 0)

    def test_invalid_input(self):
        for update in [dict(original_mp4='x'), dict(input_path='x'), dict(prompt='/tmp/input.mp4')]:
            with self.assertRaises(ValueError):
                self.run_node(**update)
        self.config['base_url'] = 'http://example.invalid'
        with self.assertRaises(ValueError):
            self.run_node()
        self.client.post.assert_not_called()

    def test_invalid_response(self):
        for content, status in [('x','incomplete'), ('','completed'), ('mock-placeholder','completed')]:
            self.reply(content,status)
            with self.assertRaises(ValueError):
                self.run_node()
        self.client.post.side_effect = RuntimeError('provider diagnostic')
        with self.assertRaisesRegex(ValueError,'^Drama request or response unavailable$') as exc:
            self.run_node()
        self.assertIsNone(exc.exception.__context__)


def sandbox():
    import os
    import shutil
    import provider_runtime as runtime
    import sitecustomize
    assert os.environ['AM114_ACCEPTANCE'] == '1' and hasattr(sitecustomize, 'install')
    assert not os.getenv('CREDENTIALS_DIRECTORY')
    with tempfile.TemporaryDirectory(dir='/tmp') as scratch, tempfile.TemporaryDirectory(dir='/tmp') as credentials:
        root = Path(scratch)
        config = Path(credentials)/'config.local.json'
        config.write_bytes(Path('/check/provider_mock_config.json').read_bytes())
        config.chmod(0o400)
        runtime.load_registry(runtime.LLM, credentials, root)
        data = params()
        assert drama.invoke(runtime.PACKAGE, data, root)[1] == DOUBLE
        print('Original passed',flush=True)
        source = root/'source.mp4'
        shutil.copyfile('/sample.mp4',source)
        data.update(video=drama.video_type()(str(source)),skill_override='短剧复刻（视频转提示词）',prompt=DOUBLE)
        assert drama.invoke(runtime.PACKAGE, data, root)[1] == DOUBLE
        print('Remake passed',flush=True)


if __name__ == '__main__':
    sandbox()
