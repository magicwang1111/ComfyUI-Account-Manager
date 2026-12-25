# 普通账号调用 ComfyUI API · Kling 4.5 多图参考生视频

用两张图生成一段 5 秒、480p 的视频。Python 负责上传图片、填写工作流、查询进度和下载 MP4。**提交生成需要在网页点一次「运行」**。普通账号仅凭 JWT 调用 `POST /prompt` 或 `/api/prompt` 会返回 `403 web_authorization_required`。

示例使用 `20261225_Kling4.5_多图参考生视频.json`。这是网页画布格式，包含 `nodes` 和 `links`。下面的代码直接读取它，不需要导出 API 版，也不需要下载其他脚本。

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

原模板的 `image_2`、`image_3` 和 `image_4` 指向同一张图，提示词只提到了前两路。Kling 会检查已连接的每一路是否都在提示词中出现。双图示例会从副本移除多余的节点 9、10 和连线 7、8，保留原文件。

```python
canvas = json.loads(workflow.read_text(encoding='utf-8-sig'))
nodes = {n['id']: n for n in canvas['nodes']}
if nodes[2]['type'] != 'Comfyui-Kling-Wrapper Kling 4.5 Reference2Video':
    raise ValueError('请核对工作流版本和节点 2')

if len(images) == 2:
    canvas['nodes'] = [n for n in canvas['nodes'] if n['id'] not in (9, 10)]
    canvas['links'] = [link for link in canvas['links'] if link[0] not in (7, 8)]
    for field in nodes[2]['inputs']:
        if field['name'] in ('image_3', 'image_4'):
            field['link'] = None
elif len(images) != 4:
    raise ValueError('本示例支持两张或四张图')

# 节点 2 的前五个参数依次是提示词、分辨率、时长、模式和画幅。
nodes[2]['widgets_values'][:5] = [text, '480p', '5', 'director', 'adaptive']
limit = call('GET', '/am/uploads/limits')['image']
for path in images:
    if path.suffix.lower() not in ('.png', '.jpg', '.jpeg') or not 0 < path.stat().st_size <= limit:
        raise ValueError(f'请检查格式或压缩图片：{path.name}')

uploaded = {}
for node_id, path in zip((3, 4, 9, 10), images):
    if path not in uploaded:
        if uploaded:
            time.sleep(61)  # 默认同一账号每 60 秒允许上传一次
        with path.open('rb') as f:
            item = call('POST', '/upload/image', data={'type': 'input'},
                        files={'image': (path.name, f, mimetypes.guess_type(path.name)[0])})
        uploaded[path] = '/'.join(filter(None, [item.get('subfolder'), item['name']]))
        print('上传成功', uploaded[path], flush=True)
    nodes[node_id]['widgets_values'][0] = uploaded[path]

ready = folder / 'Kling_待运行.json'
with ready.open('x', encoding='utf-8') as f:
    json.dump(canvas, f, ensure_ascii=False, indent=2)
print('请拖入网页编辑器：', ready)
```

**需要四张图时**，在第 1 步把 `images` 换成四张图片的路径列表，并替换 `text`。第 2 步会保留四路连线。以下代码只替换这两个变量。

```python
images = [folder / name for name in ('商品.png', '场景.png', '灯光.png', '构图.png')]
text = ('将 @image_1 的商品置于 @image_2 的场景中，参考 @image_3 的灯光和 '
        '@image_4 的构图，镜头缓慢推近。')
```

## 3. 在网页运行一次，找到任务 ID

把 `Kling_待运行.json` 拖入同一入口的 ComfyUI 网页，确认图片预览、提示词和时长，点击一次「运行」。这一步可能计费。上传图片不会自动生成视频。

```python
page = call('GET', '/api/jobs', params={'limit': 20, 'offset': 0})
for job in page['jobs']:
    print(job['id'], job['status'], job.get('created_at', ''))
```

按提交时间核对任务，复制对应行的 `id`。这里用的是 ComfyUI 的 `prompt_id`，不要填 Kling 节点显示的 `task_id` 或 `draft_id`。已有任务 ID 时可跳过列表查询。

## 4. 等待完成，下载 MP4

```python
from uuid import UUID
job_id = str(UUID(input('ComfyUI 任务 ID：').strip()))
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
| `提示词缺少引用` | 检查每条已连接图片是否有对应的 `@image_数字`，删除未连接图片的引用。 |
| 上传返回 413 或 422 | 检查图片体积、格式、尺寸和宽高比。 |
| 429 或 503 | 默认上传间隔 60 秒，状态和详情共用 5 秒，列表间隔 15 秒。按 `Retry-After` 和 `retry_after` 较大值等待。 |
| 上传超时或生成后断线 | 先核对已上传的文件或任务列表。已有 ID 时继续第 4 步，避免重复计费。 |
| 输出文件已存在 | 示例不覆盖本地文件。再次运行前换一个保存名称，下载中断时检查并移走未完成的文件。 |
