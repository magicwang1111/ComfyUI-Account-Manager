# ComfyUI 普通账号工作流 API

固定同一 HTTPS 入口，使用已登记的 mTLS 客户端证书并发送 `Authorization: Bearer <COMFY_API_KEY>`。程序无需登录。管理员首次签发和变更使用新的 Google 动态码，长期授权没有 15 分钟刷新要求。提交可能触发已有第三方服务费用。参见[安全中心配置](security-220.md)。

## 从网页登录迁移到程序调用

旧客户端请移除 `POST /login`、`COMFY_USER`、`COMFY_PASSWORD` 和获取 `jwt_token` 的代码。网页登录使用账号、验证码和浏览器会话，网页 JWT 无法授权 `/am/api/prompt`。程序的每个请求都带同一组凭据，包括查询、上传和下载。不要把网页登录 Cookie 或 `X-AM-Web-Grant` 混入程序请求。

1. 向管理员确认固定 HTTPS 入口、许可来源 IP 和端口。管理员需启用全局程序化访问和账号 API 权限，登记设备证书的 SHA-256 指纹，签发绑定该设备的独立密钥。提交还需开放专用提交开关并解除暂停。部署新版代码不会自动开放这些权限。
2. 在授权设备上配置下表参数。证书和私钥用于 TLS 握手，API Key 放在 HTTP 请求头。不要自行发送代理证明头，不要关闭服务端证书校验，也不要改用 HTTP 或直接访问后端端口。
3. 先执行 `python examples/comfy_api.py jobs` 验证只读访问，再按需上传和提交。已获长期授权的客户端重启后可继续使用，密钥过期、撤销或轮换后应更新凭据。更换设备或超出许可地址范围需管理员重新授权。

| 参数 | 用途 |
|---|---|
| `COMFY_BASE` | 管理员提供的固定 HTTPS 入口，如 `https://comfy.example.org`，不含接口路径 |
| `COMFY_CLIENT_CERT` | 已登记的客户端证书链 PEM 文件路径 |
| `COMFY_CLIENT_KEY` | 与证书匹配的私钥 PEM 文件路径，仅限授权设备上的运行账号读取 |
| `COMFY_API_KEY` | 独立密钥，由安全存储注入。未设置时示例会隐藏输入 |
| `REQUESTS_CA_BUNDLE` | 可选，使用私有 CA 时指定可信 CA 文件 |

## 管理员怎样给普通用户开通 API Key

**当前版本由管理员登记 API 设备和创建密钥。** 普通用户无权自行签发。员工可以先把以下资料交给管理员，管理员无需接触员工的电脑、密码或私钥。网页登录用的「登录设备」与「API 密钥」里的证书设备分别管理，批准浏览器不会自动批准程序。

### 第一步 · 确认公司已提供 HTTPS 入口和设备证书

如果员工还没有客户端证书，请先让公司运维提供受信任的 HTTPS 入口，并为每台设备签发独立的客户端证书，安装在实际运行程序的用户账户下。优先使用不可导出的设备私钥。仅有电脑名称、IP、浏览器登录记录或服务器网站证书时，无法完成 API 设备登记。不要随便填一串指纹，也不要把同一个证书和私钥发给多台设备。

### 第二步 · 员工在自己电脑上查指纹

Windows 用户在日常运行客户端的账号下打开 PowerShell，粘贴以下命令。它只读取当前用户证书的公开标识，不导出私钥。请对照公司签发的证书主题、签发者和有效期，选择用于该程序的客户端证书。有多张且无法确认时，交由签发人员核对。

```powershell
$sha = [System.Security.Cryptography.SHA256]::Create()
try {
    Get-ChildItem -Path Cert:\CurrentUser\My |
        Where-Object { $_.HasPrivateKey -and $_.NotBefore -le (Get-Date) -and $_.NotAfter -gt (Get-Date) } |
        ForEach-Object {
            [PSCustomObject]@{
                Device = $env:COMPUTERNAME
                Subject = $_.Subject
                Issuer = $_.Issuer
                Expires = $_.NotAfter
                SHA256 = [BitConverter]::ToString($sha.ComputeHash($_.RawData)).Replace('-', '')
            }
        } | Format-List
} finally { $sha.Dispose() }
```

没有输出表示当前用户证书库未找到有效且带私钥的证书。若 Python 程序使用独立的 PEM 文件，请对实际配置的 `COMFY_CLIENT_CERT` 执行 `openssl x509 -in client.pem -noout -fingerprint -sha256`，把 `client.pem` 换成真实的证书路径。只复制等号后的指纹。后台接受 64 位十六进制 SHA-256 指纹，可带冒号。不要填 Windows 默认的 40 位 Thumbprint，也不要填证书文件本身的文件哈希。

员工可复制以下申请单，通过公司认可的渠道提交。管理员应与签发记录核对指纹，并以服务端实际识别的来源为准。共享出口下不同设备可共用一个出口 IP。

```text
账号：
设备名称：
客户端证书 SHA-256：
用途：
需要的权限：本人任务 / 本人历史 / 本人结果 / 上传素材 / 提交任意工作流
期望有效期：
```

### 第三步 · 管理员在 8191 后台办理

1. 使用受保护的管理入口登录，进入 **安全中心 → API 密钥 → 所属账号**，选中申请人的普通账号。先核对页面显示的全局程序访问、账号授权和账号状态。
2. 在 **安全中心 → 安全策略** 核对「全局开放外部程序化访问（仍需账号授权）」。全局开关影响所有已获授权的账号，仅在入口和上线范围已确认后开启。返回 **API 密钥 → 账号策略**，为该用户勾选「允许本账号程序化访问」并保存。
3. 回到 **API 密钥**，再次核对所属账号，点击 **登记证书设备**。填写便于辨认的设备名称，粘贴已核对的 SHA-256 指纹，按提示输入管理员自己的 Google 动态码。每次敏感操作使用新码。
4. 点击 **创建 API Key**，填写密钥名称，选中刚登记的固定设备，填写允许 IP 或 CIDR（每行一项），设置有效期和实际映射的后端端口。只查任务就勾选「本人任务」。完整上传、提交和下载流程需要申请单中的五项权限。
5. 点击 **确认保存** 并完成动态码验证。完整密钥只显示一次，通过公司安全凭据交付渠道交给本人。不要发布到群聊、工单、截图或工作流里。关闭后若未保存，请使用「轮换」，旧值立即失效。
6. 在 **API 管理** 核对直连、账号权限及专用提交开关，并检查安全中心的「暂停新增 API 提交」。只签发密钥不会自动开放提交。先让员工通过同一 HTTPS 入口查询本人任务，确认返回 200，再根据业务需要提交工作流。换机或设备遗失时，在原账号下点击「撤销设备及密钥」。

### 能否由员工发起、管理员只点批准

当前版本没有 API 自助申请入口。建议后续让员工登录并完成二次验证后，在实际运行设备上申请。客户端通过证书握手证明持有私钥，服务端记录证书指纹与来源 IP，员工填写用途。管理员核对账号、来源、权限和期限后批准，申请设备再通过同一证书一次性领取密钥。审批前不生成可用密钥。这样管理员不用抄指纹或转交密钥，仍然掌握最终授权决定权。


## 接口与频率

| 方法与路径 | 请求 → 响应 | 单账号默认间隔 |
|---|---|---|
| `GET /am/uploads/limits` | → `image,video` 字节上限，默认 3/15 MiB | 详情共用 5 s |
| `POST /upload/image` | multipart `image=<单文件>,type=input` → `subfolder,name` | 60 s |
| `POST /am/api/prompt` | JSON 仅 `{"prompt":{"节点ID":{"class_type":"…","inputs":{}}}}` → `prompt_id` | 独立 60 s，运行 1、等待 1 |
| `GET /api/jobs/{prompt_id}` | → `status`，仅 `pending,in_progress` 继续轮询 | 详情共用 5 s |
| `GET /history/{prompt_id}` | `completed` 后取 `[prompt_id].outputs` | 详情共用 5 s |
| `GET /api/jobs?limit=20&offset=0` | → `jobs[].id` | 列表 15 s |
| `GET /view` | query `filename,subfolder,type=output` → 文件 | — |

`examples/comfy_api.py` 使用同一组配置。`jobs` 列出任务，`upload 文件` 上传素材，`submit 工作流.json` 提交一次且仅输出任务 ID，`wait 任务ID` 等待，`outputs 任务ID` 列出结果，`download 任务ID 序号 文件名` 下载。当前五项密钥权限不包括取消任务，取消请在网页操作。Windows 证书存储示例见 `examples/ComfyApiJobs.ps1`。

## 图片与视频通用上传规则

| 素材 | 默认单文件上限 | 尺寸和帧率 | 格式 |
|---|---:|---|---|
| 图片 | 3 MiB（3145728 字节） | 宽、高各 256～5760 px，宽 × 高默认 ≤16,000,000 | PNG、JPEG、WebP、BMP、GIF，AVIF 取决于服务端解码支持 |
| 视频 | 15 MiB（15728640 字节） | 每条视频流长边 ≤1024 px，帧率 ≤24 fps | 推荐 MP4（H.264/AAC），也可用可解码的 MOV、WebM、MKV 等 |

- 先查 `/am/uploads/limits`，按返回字节数在本地压缩。模型节点可有额外限制。
- 图片、视频均用 `POST /upload/image`，字段 `image`，保留真实文件名、扩展名和 MIME。`type=input`，可选 `subfolder`。每次一个文件，整个表单 ≤16 MiB、≤16 部分。由客户端生成边界和 Content-Length，不压缩请求体。
- 节点填写响应中的 `subfolder/name`，空目录只填 `name`。`LoadImage.inputs.image`、`LoadVideo.inputs.file`、`VHS_LoadVideo.inputs.video`、`VHS_LoadVideoFFmpeg.inputs.video`。
- Gemini 等内联请求按每次引用累加 `4 * ((文件字节数 + 2) // 3)`。默认预检预算 16 MiB 减 256 KiB 再扣提示词。15 MiB 视频单独编码约 20 MiB，混合图文时先压缩再提交。

## Python 公共代码

先运行 `python -m pip install requests`。设置 `COMFY_BASE` 为可信 HTTPS 地址，`COMFY_CLIENT_CERT` 和 `COMFY_CLIENT_KEY` 分别指向受保护的客户端证书链和私钥 PEM 文件。私有 CA 用 `REQUESTS_CA_BUNDLE` 指定，保持服务器证书校验开启。`COMFY_API_KEY` 仅由安全存储注入当前程序，交互模式可使用隐藏输入。不要把完整密钥写入脚本、命令行、查询参数、工作流或日志。执行公共代码后任选 A 或 B，提交可能计费。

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
from getpass import getpass
from urllib.parse import urlsplit
url = urlsplit(BASE)
if url.scheme != 'https' or not url.hostname or url.username is not None or url.path or url.query or url.fragment:
    raise ValueError('请指定受信任的 HTTPS 入口')
cert = (os.environ['COMFY_CLIENT_CERT'], os.environ['COMFY_CLIENT_KEY'])
key = os.getenv('COMFY_API_KEY') or getpass('API Key：')
if not re.fullmatch(r'am_live_[a-f0-9]{24}\.[A-Za-z0-9_-]{43}', key):
    raise ValueError('请使用管理员签发的独立 API Key')
headers = {'Authorization': 'Bearer ' + key}

def call(method, path, **kwargs):
    r = requests.request(method, BASE + path, headers=headers, cert=cert, timeout=(10, 130),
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


def upload_files(paths):
    if not paths:
        return {}
    limits = call('GET', '/am/uploads/limits')
    files = {}
    for path in map(Path, paths):
        mime = mimetypes.guess_type(path.name)[0] or ''
        kind = mime.partition('/')[0]
        if kind not in ('image', 'video') or not 0 < path.stat().st_size <= limits[kind]:
            raise ValueError(f'检查格式和文件大小：{path.name}')
        files[path] = mime
    uploaded = {}
    for path, mime in files.items():
        if uploaded:
            time.sleep(61)
        with path.open('rb') as f:
            item = call('POST', '/upload/image', data={'type': 'input'},
                        files={'image': (path.name, f, mime)})
        uploaded[path] = '/'.join(filter(None, [item.get('subfolder'), item['name']]))
        print('uploaded', uploaded[path], flush=True)
    return uploaded

def run(graph):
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
    return job_id, history[job_id]['outputs']

def download(item, target):
    params = {'filename': item['filename'], 'subfolder': item.get('subfolder', ''), 'type': 'output'}
    with requests.get(BASE + '/view', params=params, headers=headers, cert=cert, stream=True,
                      allow_redirects=False, timeout=(10, 130)) as r:
        if r.status_code != 200 or 'text/html' in r.headers.get('Content-Type', ''):
            raise RuntimeError('下载失败', r.status_code, r.headers.get('Retry-After'))
        with Path(target).open('xb') as f:
            for chunk in r.iter_content(256 * 1024):
                f.write(chunk)
```

## A · 通用 workflow.json

`COMFY_WORKFLOW` 指向 ComfyUI 导出的 API 格式节点表，默认 `workflow.json`。素材已在服务器时保留 `bindings = {}`。本地素材按实际节点 ID、输入字段及路径填写，可混用图片和视频。

```python
graph = json.loads(workflow.read_text(encoding='utf-8-sig'))
if not isinstance(graph, dict) or not graph or not all(
    isinstance(n, dict) and isinstance(n.get('class_type'), str)
    and isinstance(n.get('inputs'), dict) for n in graph.values()
):
    raise ValueError('使用 API 格式节点表，不带外层 prompt，不直接提交画布 nodes/links')
bindings = {
    # ('3', 'image'): folder / 'reference.png',  # LoadImage
    # ('8', 'file'): folder / 'clip.mp4',        # LoadVideo
    # ('9', 'video'): folder / 'clip.mp4',       # VHS_LoadVideo
}
for node_id, field in bindings:
    if field not in graph[node_id]['inputs']:
        raise ValueError((node_id, field))
uploaded = upload_files(bindings.values())
for (node_id, field), path in bindings.items():
    graph[node_id]['inputs'][field] = uploaded[Path(path)]
# graph['6']['inputs']['text'] = '新的提示词'  # 按实际节点修改
job_id, outputs = run(graph)
print(outputs)
# item = outputs['输出节点ID']['images'][0]  # 按实际输出字段选择文件
# download(item, folder / Path(item['filename']).name)
```

## B · 画布范例 `20261225_Kling4.5_多图参考生视频.json`

仅本范例使用以下节点编号和参数。`COMFY_WORKFLOW` 指向该画布 JSON。示例用静态 PNG/JPEG，每边 ≥300 px，宽高比 2:5～5:2，同时满足通用上限。四图时扩展 `images`，提示词逐张引用 `@image_1` 至 `@image_4`。

```python
data = json.loads(workflow.read_text(encoding='utf-8-sig'))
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
uploaded = upload_files(images)
graph = {}
inputs = dict(zip(('prompt', 'resolution', 'duration', 'prompt_mode', 'aspect_ratio', 'watermark'),
                  nodes[2]['widgets_values'][:6]))
inputs.update(prompt=text, resolution='480p', duration='5')
for index, (node_id, path) in enumerate(zip((3, 4, 9, 10), images), 1):
    graph[str(node_id)] = {'class_type': 'LoadImage', 'inputs': {'image': uploaded[path]}}
    inputs[f'image_{index}'] = [str(node_id), 0]

graph['2'] = {'class_type': nodes[2]['type'], 'inputs': inputs}
graph['5'] = {'class_type': nodes[5]['type'], 'inputs': {'video_url': ['2', 0]}}

job_id, outputs = run(graph)
files = outputs.get('5', {}).get('images', [])
video = next(f for f in files if f.get('type') == 'output' and f['filename'].lower().endswith('.mp4'))
download(video, folder / f'Kling_{job_id}.mp4')
```

## 错误码

取 `error` 或 `error.type`，节点错误查 `node_errors`。仅明确拒绝且 `retryable=true` 时有限次重试，等待至少 `max(Retry-After, retry_after)` 秒。超时、断线、未知 5xx 先查列表，已有 `prompt_id` 只查原任务，禁止自动重提。

| HTTP | 错误码 | 触发条件 / 处理 |
|---|---|---|
| 400 | `invalid_workflow` | 画布直传、重复包装 `prompt`、额外顶层字段或节点格式错误 |
| 400 | `invalid_pagination` | `limit` 取 1～20，`offset` 取 0～1000 |
| TLS 握手失败 | 可能没有 HTTP 响应 | 核对入口域名、CA、证书有效期及证书与私钥是否匹配 |
| 401 | `invalid_api_key`、`api_key_revoked` | 核对密钥是否完整、已轮换或已撤销。不要自动登录或重复提交 |
| 403 | `https_required`、`api_device_denied` | 核对 HTTPS、设备证书登记及受信代理的证书验证配置 |
| 403 | `api_ip_denied`、`api_port_denied`、`api_scope_denied` | 核对实际出口 IP、授权端口和本次操作的密钥权限 |
| 403 | `api_inactive`、`api_expired` | 请管理员检查账号、设备、密钥状态与有效期 |
| 403 | `PROGRAMMATIC_API_DISABLED`、`api_prompt_paused` | 联系管理员确认全局及账号开关、提交暂停状态，禁止自动重提 |
| 409 | 以接口响应为准 | 核对账号端口冲突 |
| 403 | `api_bearer_required`、`web_authorization_required` | 使用独立 API Key、设备证书和 `/am/api/prompt`，禁用 `/prompt`、`/api/prompt`，不传 `X-AM-Web-Grant` |
| 403 | `api_permission_denied`、`api_user_disabled` | 缺少操作权限或账号 API 已暂停 |
| 408 / 411 | `upload_timeout`、`content_length_required` | 上传超时先核实文件，上传必须有 Content-Length |
| 413 | `request_body_too_large` | 明确 Content-Length，工作流或上传表单 ≤16 MiB |
| 413 | `image_too_large`、`video_too_large` | 压缩至单文件上限内 |
| 413 | `inline_media_too_large`、`inline_video_too_large` | 减少重复引用，压缩 Base64 编码后的素材总量 |
| 415 / 422 | `invalid_upload_form` | 使用未压缩 multipart，单文件，最多 16 部分 |
| 422 | `invalid_image_metadata`、`invalid_video_metadata` | 检查真实格式、文件完整性、视频流和帧率，必要时重新编码 |
| 415 | `invalid_workflow` | 用 application/json，不传 Content-Encoding |
| 422 | `image_pixels_exceeded`、`image_limit_exceeded`、`video_limit_exceeded` | 减小像素、尺寸或帧率，视频长边 ≤1024 px、≤24 fps |
| 429 | `api_task_rate_limited`、`api_user_rate_limited`、`api_user_poll_limited`、`api_user_cooldown` | 提交、上传、查询超频或冷却 |
| 429 | `api_user_queue_full`、`api_global_queue_full`、`api_user_concurrency_exceeded`、`api_global_concurrency_exceeded` | 等待任务释放名额 |
| 429 | `api_user_upload_busy`、`api_global_upload_busy`、`api_global_rate_limited`、`api_global_poll_limited` | 上传或查询通道已满 |
| 429 | `api_user_download_limited`、`api_global_download_busy` | 降低并行下载数 |
| 503 | `api_web_priority`、`api_web_queue_active`、`api_web_capacity_reserved`、`api_processing_busy` | 网页优先或处理通道已满 |
| 503 | `api_cpu_busy`、`api_system_overloaded`、`api_memory_low`、`api_disk_io_busy`、`api_recovery_pending` | 资源超限或恢复中 |
| 503 | `api_isolation_unavailable`、`security_or_storage_unavailable` | 停止请求，联系管理员检查运行环境和安全存储 |
| 503 | `api_globally_disabled`、`api_resource_monitor_unavailable` | API 暂停或监控不可用 |
| 507 | `api_disk_space_low`、`api_disk_reservation_failed` | 磁盘余量或预留空间不足 |
| 节点错误 | `提示词缺少引用` | 补齐已连接图片的 `@image_N` |
