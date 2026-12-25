# ComfyUI 普通账号 API

固定同一 HTTPS 入口。登录后发送 `Authorization: Bearer <jwt_token>`。提交可能计费。

| 方法与路径 | 请求 → 响应 | 单账号默认间隔 |
|---|---|---|
| `POST /login` | form `username,password` → `jwt_token` | — |
| `GET /am/uploads/limits` | → `image,video` 字节上限，默认 3/15 MiB | 详情共用 5 s |
| `POST /upload/image` | multipart `image=<单文件>,type=input` → `subfolder,name` | 60 s |
| `POST /am/api/prompt` | JSON 仅 `{"prompt":节点表}` → `prompt_id` | 独立 60 s，运行 1、等待 1 |
| `GET /api/jobs/{prompt_id}` | → `status`，仅 `pending,in_progress` 继续轮询 | 详情共用 5 s |
| `GET /history/{prompt_id}` | `completed` 后取 `[prompt_id].outputs` | 详情共用 5 s |
| `GET /api/jobs?limit=20&offset=0` | → `jobs[].id` | 列表 15 s |
| `GET /view` | query `filename,subfolder,type=output` → 文件 | — |

## Python · `python -m pip install requests`

- 环境变量 `COMFY_BASE`、`COMFY_USER`、`COMFY_PASSWORD`、`COMFY_WORKFLOW`（默认 `workflow.json`）。
- API 格式直接读取 `{"节点ID":{"class_type":"…","inputs":{}}}`，完成后输出 `outputs`。
- 画布仅支持 `20261225_Kling4.5_多图参考生视频.json`。同目录 `验证样片/ball.png`、`hills.png`，自动上传并下载 MP4。四图时改 `images` 和 `text`，逐张引用 `@image_1` 至 `@image_4`。
- Kling 静态 PNG/JPEG，每边 300～5760 px，≤1600 万像素，宽高比 2:5～5:2。

```python
import re
import json
import mimetypes
import time
import os
from pathlib import Path
import requests

BASE = os.environ['COMFY_BASE'].rstrip('/')
workflow = Path(os.getenv('COMFY_WORKFLOW', 'workflow.json'))
folder = workflow.parent
headers = {}

def call(method, path, **kwargs):
    r = requests.request(method, BASE + path, headers=headers, timeout=(10, 130),
                         allow_redirects=False, **kwargs)
    if r.status_code != 200:
        try:
            body = r.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        raise RuntimeError(r.status_code, body.get('error'), body.get('request_id'),
                           r.headers.get('Retry-After'), body.get('retry_after'))
    return r.json()

auth = call('POST', '/login', data={'username': os.environ['COMFY_USER'], 'password': os.environ['COMFY_PASSWORD']})
headers['Authorization'] = 'Bearer ' + auth['jwt_token']

data = json.loads(workflow.read_text(encoding='utf-8-sig'))
if 'nodes' not in data:
    graph = data  # API 格式，引用素材已上传
else:
    images = [folder / '验证样片' / name for name in ('ball.png', 'hills.png')]
    text = ('将 @image_1 中的球放在 @image_2 的山坡上，保留球的颜色和纹理。'
            '镜头从侧前方缓慢推近，最后停在球的特写。')

    nodes = {n['id']: n for n in data['nodes']}
    if nodes[2]['type'] != 'Comfyui-Kling-Wrapper Kling 4.5 Reference2Video':
        raise ValueError('请核对工作流版本和节点 2')
    if len(images) not in (2, 4):
        raise ValueError('本示例支持两张或四张图')

    refs = {f'@image_{i}' for i in range(1, len(images)+1)}
    if set(re.findall(r'@image_[0-9]+', text)) != refs:
        raise ValueError('提示词引用必须与图片一一对应')
    limit = call('GET', '/am/uploads/limits')['image']
    for path in images:
        if path.suffix.lower() not in ('.png', '.jpg', '.jpeg') or not 0 < path.stat().st_size <= limit:
            raise ValueError(f'请检查格式或压缩图片：{path.name}')

    uploaded = {}
    graph = {}
    inputs = dict(zip(('prompt', 'resolution', 'duration', 'prompt_mode', 'aspect_ratio', 'watermark'),
                      nodes[2]['widgets_values'][:6]))
    inputs.update(prompt=text, resolution='480p', duration='5')
    for index, (node_id, path) in enumerate(zip((3, 4, 9, 10), images), 1):
        if path not in uploaded:
            if uploaded:
                time.sleep(61)  # 同一账号默认每 60 秒可上传一次
            with path.open('rb') as f:
                item = call('POST', '/upload/image', data={'type': 'input'},
                            files={'image': (path.name, f, mimetypes.guess_type(path.name)[0])})
            uploaded[path] = '/'.join(filter(None, [item.get('subfolder'), item['name']]))
            print('上传成功', uploaded[path], flush=True)
        graph[str(node_id)] = {'class_type': 'LoadImage', 'inputs': {'image': uploaded[path]}}
        inputs[f'image_{index}'] = [str(node_id), 0]

    graph['2'] = {'class_type': nodes[2]['type'], 'inputs': inputs}
    graph['5'] = {'class_type': nodes[5]['type'], 'inputs': {'video_url': ['2', 0]}}

reply = call('POST', '/am/api/prompt', json={'prompt': graph})
job_id = reply['prompt_id']
print('已入队，请保存任务 ID', job_id, flush=True)

for _ in range(100):
    time.sleep(6)  # 单任务查询和历史详情共用默认 5 秒间隔
    state = call('GET', f'/api/jobs/{job_id}')['status']
    print(state, flush=True)
    if state == 'completed':
        break
    if state not in ('pending', 'in_progress'):
        raise RuntimeError(f'任务状态为 {state}，停止轮询')
else:
    raise TimeoutError('已停止查询，任务可能仍在运行，可稍后用原 ID 继续查询')

time.sleep(6)
history = call('GET', f'/history/{job_id}')
if 'nodes' not in data:
    print(history[job_id]['outputs'])
    raise SystemExit(0)
files = history.get(job_id, {}).get('outputs', {}).get('5', {}).get('images', [])
video = next((f for f in files if f.get('type') == 'output'
              and f['filename'].lower().endswith('.mp4')), None)
if video is None:
    raise RuntimeError('未找到节点 5 的 MP4，请检查任务 ID 和预览节点输出')
params = {'filename': video['filename'], 'subfolder': video.get('subfolder', ''), 'type': 'output'}
target = folder / f'Kling_{job_id}.mp4'
with requests.get(BASE + '/view', params=params, headers=headers, stream=True,
                  allow_redirects=False, timeout=(10, 130)) as r:
    if r.status_code != 200 or 'text/html' in r.headers.get('Content-Type', ''):
        raise RuntimeError('下载失败', r.status_code, r.headers.get('Retry-After'))
    with target.open('xb') as f:
        for chunk in r.iter_content(256 * 1024):
            f.write(chunk)
print('已保存', target)
```

## 错误码

取 `error` 或 `error.type`，节点错误查 `node_errors`。仅明确拒绝且 `retryable=true` 时有限次重试，等待至少 `max(Retry-After, retry_after)` 秒。超时、断线、未知 5xx 先查列表，已有 `prompt_id` 只查原任务，禁止自动重提。

| HTTP | 错误码 | 触发条件 / 处理 |
|---|---|---|
| 400 | `invalid_workflow` | 画布直传、重复包装 `prompt`、额外顶层字段或节点格式错误 |
| 400 | `invalid_pagination` | `limit` 取 1～20，`offset` 取 0～1000 |
| 401 / 409 | 以登录响应为准 | 凭证失效 / 账号端口冲突 |
| 403 | `api_bearer_required`、`web_authorization_required` | 使用 Bearer 和 `/am/api/prompt`，禁用 `/prompt`、`/api/prompt`，不传 `X-AM-Web-Grant` |
| 403 | `api_permission_denied`、`api_user_disabled` | 缺少操作权限或账号 API 已暂停 |
| 408 / 411 | `upload_timeout`、`content_length_required` | 上传超时先核实文件，上传必须有 Content-Length |
| 413 | `request_body_too_large` | 明确 Content-Length，工作流或上传表单 ≤16 MiB |
| 413 | `image_too_large`、`video_too_large` | 压缩至单文件上限内 |
| 413 | `inline_media_too_large`、`inline_video_too_large` | 减少重复引用，压缩 Base64 编码后的素材总量 |
| 415 | `invalid_workflow` | 用 application/json，不传 Content-Encoding |
| 422 | `image_pixels_exceeded`、`image_limit_exceeded`、`video_limit_exceeded` | 减小像素、尺寸或帧率，视频长边 ≤1024 px、≤24 fps |
| 429 | `api_task_rate_limited`、`api_user_rate_limited`、`api_user_poll_limited`、`api_user_cooldown` | 提交、上传、查询超频或冷却 |
| 429 | `api_user_queue_full`、`api_global_queue_full`、`api_user_concurrency_exceeded`、`api_global_concurrency_exceeded` | 等待任务释放名额 |
| 429 | `api_user_upload_busy`、`api_global_upload_busy`、`api_global_rate_limited`、`api_global_poll_limited` | 上传或查询通道已满 |
| 429 | `api_user_download_limited`、`api_global_download_busy` | 降低并行下载数 |
| 503 | `api_web_priority`、`api_web_queue_active`、`api_web_capacity_reserved`、`api_processing_busy` | 网页优先或处理通道已满 |
| 503 | `api_cpu_busy`、`api_system_overloaded`、`api_memory_low`、`api_disk_io_busy`、`api_recovery_pending` | 资源超限或恢复中 |
| 503 | `api_globally_disabled`、`api_resource_monitor_unavailable` | API 暂停或监控不可用 |
| 507 | `api_disk_space_low`、`api_disk_reservation_failed` | 磁盘余量或预留空间不足 |
| 节点错误 | `提示词缺少引用` | 补齐已连接图片的 `@image_N` |
