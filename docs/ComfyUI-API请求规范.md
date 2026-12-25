# 普通账号调用 ComfyUI API · Kling 4.5 多图参考生视频

普通账号用 **`POST /am/api/prompt`** 提交工作流。下面用两张图生成一段 5 秒、480p 的 Kling 视频，依次完成登录、上传、提交、轮询和下载。提交生成可能计费。`/prompt` 和 `/api/prompt` 保留给网页流程，直连请使用专用接口。

示例基于 `20261225_Kling4.5_多图参考生视频.json`。它是包含 `nodes`、`links` 的画布文件。代码会读取模板中的参数并构造 API 节点表，不需要手动转换或点击网页。如果已经有导出的 API 格式 `workflow.json`，可以直接看第 3 节的简写。

## 1. 准备图片并登录

安装 `python -m pip install requests`。在同一个 Python 会话中按顺序运行下面的代码。替换服务入口、工作流目录和图片路径。使用与网页相同的账号和入口。

| 参考图 | 示例文件 | 工作流节点 | 提示词中的名称 |
|---|---|---|---|
| 主体 | `验证样片/ball.png` | 3 | `@image_1` |
| 场景 | `验证样片/hills.png` | 4 | `@image_2` |

图片用静态 PNG 或 JPEG，默认每张最多 3 MiB，宽高各 300～5760 像素，总像素不超过 1600 万，宽高比在 2:5 到 5:2 之间。

```python
import json
import mimetypes
import time
from getpass import getpass
from pathlib import Path
import requests

BASE = 'https://comfy.example.com'  # 替换为服务提供的 HTTPS 入口，末尾不带斜杠
folder = Path(r'D:\Comfyui-workflow\20261226kling4.5')
workflow = folder / '20261225_Kling4.5_多图参考生视频.json'
images = [folder / '验证样片' / name for name in ('ball.png', 'hills.png')]
text = ('将 @image_1 中的球放在 @image_2 的山坡上，保留球的颜色和纹理。'
        '镜头从侧前方缓慢推近，最后停在球的特写。')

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

auth = call('POST', '/login', data={'username': input('账号：'), 'password': getpass('密码：')})
headers['Authorization'] = 'Bearer ' + auth['jwt_token']
```

## 2. 上传图片，填入工作流

原模板的第 2～4 路引用同一张图，提示词却只提到了前两路。Kling 要求每一路都在提示词中出现。这里仅连接传入的两张图片，保留原模板不变。请一次执行第 1～4 节的主代码块，避免重复提交。

```python
canvas = json.loads(workflow.read_text(encoding='utf-8-sig'))
nodes = {n['id']: n for n in canvas['nodes']}
if nodes[2]['type'] != 'Comfyui-Kling-Wrapper Kling 4.5 Reference2Video':
    raise ValueError('请核对工作流版本和节点 2')
if len(images) not in (2, 4):
    raise ValueError('本示例支持两张或四张图')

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
```

**要用四张图**，在执行第 2 步前将第 1 步的 `images` 替换为四个 `Path` 对象组成的列表，并在 `text` 中逐一说明 `@image_1`、`@image_2`、`@image_3`、`@image_4` 的用途。例如「将 @image_1 的商品放在 @image_2 的场景中，参考 @image_3 的灯光和 @image_4 的构图，镜头缓慢推近」。

## 3. 提交一次并获取任务 ID

```python
reply = call('POST', '/am/api/prompt', json={'prompt': graph})
job_id = reply['prompt_id']
print('已入队，请保存任务 ID', job_id, flush=True)
```

成功响应示例

```json
{"prompt_id":"12345678-1234-4321-8123-123456789abc","number":12,"node_errors":{}}
```

**已有 API 格式的工作流**时，在第 1 步登录后用 `graph = json.loads(Path('workflow.json').read_text(encoding='utf-8-sig'))` 替代第 2 步，确认文件引用已在服务器上，再执行第 3 步。外层只传 `prompt`，节点参数写在 `graph[节点编号]['inputs']` 中。其他工作流的输出节点编号和文件格式可能不同。

超时或断线时，先调用 `call('GET', '/api/jobs', params={'limit': 20, 'offset': 0})` 查找已有任务。取对应的 `id` 赋给 `job_id`，继续第 4 步。不要用 Kling 的 `task_id` 或 `draft_id`，也不要盲目重新提交。

## 4. 等待完成，下载 MP4

```python
for _ in range(100):
    time.sleep(6)  # 单任务查询和历史详情共用默认 5 秒间隔
    state = call('GET', f'/api/jobs/{job_id}')['status']
    print(state, flush=True)
    if state == 'completed':
        break
    if state not in ('pending', 'in_progress'):
        raise RuntimeError(f'任务状态为 {state}，请查看网页任务详情')
else:
    raise TimeoutError('已停止查询，任务可能仍在运行，可稍后用原 ID 继续查询')

time.sleep(6)
history = call('GET', f'/history/{job_id}')
# 本工作流的节点 5 是 Kling Preview Video，MP4 文件信息放在 images 中。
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

## 常见问题

| 遇到的情况 | 处理方式 |
|---|---|
| 登录返回 401 或 409 | 检查账号密码，确认入口与当前网页一致。不要跨端口反复登录。 |
| 403 `api_permission_denied` 或 `api_user_disabled` | 联系管理员确认账号的提交、上传、查询、下载权限。 |
| 403 `web_authorization_required` | 检查是否误用了 `/prompt` 或 `/api/prompt`。 |
| 400 `invalid_workflow` | 检查是否把画布 JSON 直接提交，或多包了一层 `prompt`。 |
| `提示词缺少引用` | 检查每条已连接图片是否有对应的 `@image_数字`，删除未连接图片的引用。 |
| 上传返回 413 或 422 | 检查图片体积、格式、尺寸和宽高比。 |
| 429 或 503 | 默认工作流提交与上传各自间隔 60 秒，状态和详情共用 5 秒，列表间隔 15 秒。按 `Retry-After` 和 `retry_after` 较大值等待。 |
| 上传超时或生成后断线 | 先核对已上传的文件或任务列表。已有 ID 时继续第 4 步，避免重复计费。 |
| 输出文件已存在 | 示例不覆盖本地文件。再次运行前换一个保存名称，下载中断时检查并移走未完成的文件。 |
