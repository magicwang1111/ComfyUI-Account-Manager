"""Paid, opt-in synthetic test. Run in the respective isolated 114 unit only.

Never use customer inputs. Keep STATE_DIRECTORY between invocations. The x-mode
receipts guard each billable POST, including when acknowledgement is uncertain.
The recover action can only poll and download a previously accepted video.
"""
import asyncio
import io
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
from urllib.parse import urlsplit

import provider_drama as drama
import provider_runtime as runtime
import provider_service as service
import provider_video as video
import provider_wire as wire
from provider_methods import METHODS, clean_inputs

HAPPY = 'HappyWan Preview Reference To Video'


def record(state, name, value='started'):
    with (state / name).open('x', encoding='utf8') as dest:
        dest.write(value)
        dest.flush()
        os.fsync(dest.fileno())
    print('receipt', name, flush=True)


def roundtrip(item, root):
    stream = io.BytesIO()
    wire.dump(item, stream, roots=(root,))
    stream.seek(0)
    return wire.load(stream, media_dir=root)


def frames():
    import numpy as np
    import torch
    from PIL import Image, ImageDraw
    for i, color in enumerate(('#ffbb19', '#ee594e', '#41cba3', '#2c95df', '#eb76c4', '#9353c2')):
        frame = Image.new('RGB', (512, 512), '#faf6ea')
        draw = ImageDraw.Draw(frame)
        x, y = 120 + 54*i, 275 - (i*(5-i))*21
        draw.ellipse((x-91, 395, x+91, 420), fill='#c7c5c0')
        draw.ellipse((x-90, y-90, x+90, y+90), fill=color)
        draw.ellipse((x-53, y-60, x-21, y-27), fill='white')
        yield torch.from_numpy(np.array(frame, dtype=np.float32) / 255).unsqueeze(0)


def reference(root):
    path = root / 'synthetic.mp4'
    subprocess.run(['/usr/bin/ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
                    'testsrc2=s=540x960:r=25:d=4,noise=alls=10:allf=t', '-f', 'lavfi', '-i',
                    'sine=frequency=440:duration=4', '-threads', '2', '-c:v', 'libx264', '-crf', '6',
                    '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', '-c:a', 'aac', str(path)],
                   capture_output=True, check=True, timeout=60)
    print('source_bytes', path.stat().st_size, flush=True)
    wire.require(7_125_000 < path.stat().st_size < 64 << 20)
    return wire.video_type()(str(path))


def qwen(root, state):
    import httpx
    sync, async_send = httpx.Client.send, httpx.AsyncClient.send

    async def traced(client, request, **kw):
        phase = {'/api/v1/uploads':'policy', '/':'temporary',
                 '/compatible-mode/v1/chat/completions':'omni'}[request.url.path]
        if phase == 'omni':
            wire.require(request.headers.get('x-dashscope-ossresourceResolve') == 'enable')
            record(state, 'omni.started')
        reply = await async_send(client, request, **kw)
        print(phase, reply.status_code, flush=True)
        return reply

    def response(client, request, **kw):
        wire.require(request.url.path == '/compatible-mode/v1/responses')
        record(state, 'max.started')
        reply = sync(client, request, **kw)
        print('max', reply.status_code, flush=True)
        if reply.status_code == 200:
            payload = reply.json()
            if re.fullmatch('[a-zA-Z0-9_-]{1,160}', str(payload.get('id') or '')):
                record(state, 'max.id', payload['id'])
        return reply

    httpx.Client.send, httpx.AsyncClient.send = response, traced
    params = dict(prompt='合成测试素材，参考片仅取色彩运动节奏。图1至图6是六个不同颜色的弹力球。'
                         '只返回一段可直接交给HappyWan的两秒竖屏动画中文提示词，120字以内。'
                         '六个球在米白地面依次轻弹，固定机位，轻微弹跳音效，无人物，无文字。',
                  agent_model='qwen4-max', skill_override='短剧复刻（视频转提示词）', video=reference(root),
                  thinking_level='medium', video_fps=0, publish_to_oss=False, image_model='gpt-image-2',
                  max_agent_turns=20, output_dir='ComfyUI-LLM-Agent')
    params.update({f'reference_images.image{i}': v for i, v in enumerate(frames())})
    output = drama.generate(runtime.PACKAGE, roundtrip(params, root), root)
    prompt = roundtrip(output, root)
    wire.require(0 < len(prompt) <= 20000)
    record(state, 'delivery.txt', prompt)
    print('text_chars', len(prompt), flush=True)


def happy(registry, root, state, recover):
    import requests
    import torch
    module = sys.modules[runtime.PACKAGE+'.happywan_nodes']
    send = requests.Session.send

    def traced(client, request, **kw):
        if request.method == 'POST':
            wire.require(not recover and urlsplit(request.url).path.endswith('/video-synthesis'))
            record(state, 'wan.started')
        elif recover:
            wire.require(request.method == 'GET')
        reply = send(client, request, **kw)
        print('wan_http', request.method, reply.status_code, flush=True)
        return reply

    requests.Session.send = traced
    hosts = video.approved_hosts(HAPPY)
    if recover:
        task = (state/'accepted.id').read_text('utf8')
        wire.require(re.fullmatch('[a-zA-Z0-9_-]{1,160}', task))
        with module.HappyWanClient(module._api_config(module.load_json_config())) as client:
            detail = client.wait_for_task(task)
            result = module.video_result(detail, module.TaskSubmission(task, ''))
            url = result.video_url
    else:
        original = module.HappyWanClient.create_video

        def create(client, request):
            wire.require(request.duration == 2 and request.model == 'happywan' and len(request.file_infos) == 8)
            result = original(client, request)
            wire.require(re.fullmatch('[a-zA-Z0-9_-]{1,160}', result.task_id))
            record(state, 'accepted.id', result.task_id)
            return result

        module.HappyWanClient.create_video = create
        params = dict(prompt=(state/'delivery.txt').read_text('utf8'), duration=2, resolution='720P',
                      ratio='9:16', model='happywan', reference_task_type='reference', audio=True,
                      return_last_frame=False)
        params.update({f'image_{i:02}': v for i, v in enumerate(frames(), 1)})
        t = torch.arange(3*48000, dtype=torch.float32)/48000
        for i, freq in enumerate((440, 660), 1):
            wave = .15*torch.sin(2*torch.pi*freq*t)*torch.exp(-4*(t % 1))
            params[f'audio_{i:02}'] = dict(waveform=wave.repeat(1, 2, 1), sample_rate=48000)
        cls = registry[HAPPY]
        inputs = clean_inputs(cls, METHODS[HAPPY][1], roundtrip(params, root), root, name=HAPPY)
        url = cls().generate(**inputs)[0]
    host = urlsplit(url).hostname or ''
    print('result_host', host if video.HOST.fullmatch(host) and host.endswith('.aliyuncs.com') else 'other',
          'valid_url', video.result_host(url, hosts) == host, flush=True)
    local = asyncio.run(video.download_result(url, root, hosts))
    preview = roundtrip((local, '', ''), root)[0]
    import av
    with av.open(preview) as container:
        track = container.streams.video[0]
        count = sum(1 for _ in container.decode(video=0))
        print('preview', track.width, track.height, count, 'frames', container.duration, 'us', flush=True)
        wire.require(count > 1 and track.width < track.height and 1500000 <= container.duration <= 2500000)
    with open(preview, 'rb') as source, (state/'preview.mp4').open('xb') as dest:
        shutil.copyfileobj(source, dest)


def main():
    action, = sys.argv[1:]
    wire.require(os.geteuid() != 0 and not os.getenv('AM114_ACCEPTANCE'))
    wire.require(action in ('paid-llm', 'paid-wan', 'recover-wan'))
    key = action.split('-')[1]
    state = Path(os.environ['STATE_DIRECTORY'])
    wire.require(state == Path('/var/lib/am114-trial-'+key) and state.resolve(strict=True) == state)
    wire.require(state.stat().st_uid == os.geteuid() and (state.stat().st_mode & 0o777) == 0o700)
    if action.startswith('paid-'):
        wire.require(not (state/('omni.started' if key == 'llm' else 'wan.started')).exists())
    sys.addaudithook(service.network_policy)
    with tempfile.TemporaryDirectory(dir='/tmp') as task:
        plugin = runtime.LLM if key == 'llm' else runtime.WAN
        registry = runtime.load_registry(plugin, os.environ['CREDENTIALS_DIRECTORY'], task)
        if key == 'llm':
            qwen(Path(task), state)
        else:
            happy(registry, Path(task), state, action == 'recover-wan')
    print('finished', action, flush=True)


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        # Never include exception messages, raw response data or signed URLs in the journal.
        print('stage_failed', type(exc).__name__, flush=True)
        for frame in traceback.extract_tb(exc.__traceback__)[-12:]:
            print('at', Path(frame.filename).name, frame.name, frame.lineno, flush=True)
        sys.exit(1)
