# ComfyUI API 请求规范

## 114 共享池员工 API 候选协议

**正式开放仍被阻断。** 下列接口属于 114 员工画布的统一 HTTPS 入口 `https://172.16.4.114`。安装、示例与 AI 操作见[客户端手册](../client/README.md)。部署条件见[验收与回退](114-员工API验收与回退.md)。下文 220 的端口、认证和申请步骤只适用于对应旧环境。

### 身份和传输

员工先在已授权设备的登录态页面 `/am/employee` 用新的六位 Google Authenticator 动态码申请。浏览器只接收状态。本机辅助程序用同一员工证书在同一来源 IP 领取凭据，使用 Windows 当前用户 DPAPI 保存，随后调用 `/am/api/me` 确认激活。初始化最多 300 秒。期间可领取同一凭据，首次认证成功即清除领取密文。网关重启会丢失未领取凭据的解密能力，尚未领取时请重新验证。已在本地密封的凭据可在剩余窗口内用 `comfy-am status` 确认。已激活的凭据无需按窗口续签。

业务请求由客户端在 TLS 中携带员工证书及唯一的 `Authorization` Bearer 头。禁止凭据参数、浏览器 Cookie、Origin、自动跳转、代理转发、Web Grant、内部端口和自报来源。绑定的是直连 TLS 对端的单个规范化地址。未登记、证书或账号失效、未在受管设备清单中或资格关闭均拒绝访问。现有员工工作区、节点、上传、历史和查看权限仍生效。`POST /prompt` 和 `POST /api/prompt` 不接受程序身份。网页保留已有提交路径。

### 业务接口

|方法与路径|请求与结果|
|---|---|
|`GET /am/api/me`|本人标识、来源、签发时间、Key 和证书尾部摘要、申请资格、设备、IP、查询与提交状态|
|`GET /am/api/capabilities`|查看 `submit`、`inflight`、`upload`、`view`、`history`、`mask` 和校验模式|
|`GET /object_info`|按当前工作区读取原生定义。`brief=1` 精简，`q` 按名称、显示名或分类搜索，重复传 `class_type` 选取多个类，未返回的名称由 SDK 列入 `missing`|
|`GET /object_info/{node_class}`|对类名按 URL 路径段编码。返回以实际类名为键的定义。不存在或不可见返回 404。含斜杠的类名用多选查询|
|`POST /am/api/validate`|和提交相同的 JSON。只检查公开的节点定义、类型、枚举、范围、连接、输出、局部目标和工作区素材，不入队，不执行第三方校验或生成。`valid` 仅表示静态检查结论，检查 `errors`、`unchecked`、`node_errors`、`permission` 和 `native_validation=not_run`|
|`GET /am/uploads/limits`|文件字节和图片像素上限。节点还有各自的解码约束|
|`POST /upload/image`、`/upload/video`、`/upload/audio`|multipart/form-data，单文件，字段为 `image`、`video` 或 `audio`，类型为 input。通用 image 路径也接受音视频。返回 `name`、`type`、`subfolder`。引用用非空子目录和名称以 `/` 拼接|
|`POST /upload/mask`|上传同尺寸单帧 PNG 遮罩和 `original_ref` JSON 字符串，指明可读原图的 filename、type、subfolder。生成合并 alpha 的新 PNG，不更改原图|
|`GET /am/api/uploads`|本人 input 根目录最多 5000 个允许的普通文件名。子目录保留上传响应作为凭据之外的素材引用|
|`POST /am/api/prompt`|专用提交。首个成功响应保留原生结果并增加 request_id。见下方防重规则|
|`GET /am/api/requests/{request_id}`|按本人业务编号核对。返回 state、detail_status、prompt_id 或 null 和 reconciliation_required。新编号未找到时返回 404，不能据此推断请求一定没有到达|
|`GET /api/jobs`、`GET /api/jobs/{prompt_id}`|本人任务。列表支持原有 offset、limit 等查询。单项补充请求号、状态、已知时刻、耗时、等待轮次、节点、诊断、核对和可取消标记。SDK 可批量按 ID 读取|
|`GET /history/{prompt_id}`|原生工作区历史，净化内部字段。SDK 递归读取 outputs 内的媒体描述和本地 view 链接，未知插件字段以实际历史为准|
|`GET /view`|以 filename、type、subfolder 读取本人文件。支持单个 Range，成功返回 200 或 206。客户端下载到临时文件，验证长度后原子替换|
|`POST /am/api/jobs/{prompt_id}/cancel`|只允许取消本人从未开始的首次排队 API 任务。409 表示无法安全取消，不代表上游已经取消|

定义响应的 `ETag` 和 `X-AM-Definition-Version` 是当前结果的内容摘要。可发送 `If-None-Match` 取得 304。网关最多保留 8 份按实例与工作区分隔的定义，5 秒内复用，上传成功清除对应缓存，`refresh=1` 强制刷新。校验从 Worker 重新读取定义。提交由既有原生校验器作最终判定。模型选项、动态参数及局部执行按安装版本处理，AI 不应猜测缺失的选项。

API Format 请求为 UTF-8 `application/json`，需 Content-Length，最大 4 MiB，不接受请求压缩。把[示例图](../examples/employee-preview.json)置于 `prompt` 对象，SDK 可自动包裹。保留 `partial_execution_targets`、`front`、`number` 和现有合法的客户端及工作流元数据。画布 `nodes` 数组不能直接提交，请从原画布导出 API Format。不要将凭据写入节点、元数据或业务编号。

媒体单文件最多 256 MiB，multipart 整体额外允许 16 KiB。原件通过检查后按原字节存放，服务端给出独立文件名。静态 PNG、JPEG、WebP、BMP、GIF 最大 4096² 像素、长边 5760，拒绝多帧。音视频沿用 ffprobe 检查，最长 900 秒，最多 8 流，音频最多 8 声道和 192 kHz。视频长边至多 4096、像素至多 4096×2160、帧率至多 120、估算总帧数至多 54000。具体后缀见 `deploy/canvas_media.py`。上传断线后 SDK 只接受唯一新增且下载逐字节相同的文件，否则报告待核对。

### 防重、故障与恢复

SDK 在联网前持久保存独立编号和内容摘要。`Idempotency-Key` 为 1 至 128 位 ASCII，首位字母、数字、下划线或连字符，其余可加点、冒号，不得含 Key 前缀。摘要覆盖排序后的完整 JSON，保留数组顺序。同账号同号同内容返回原任务或 202 processing，不同内容返回 409 `idempotency_conflict`。未带头仍可提交，服务端生成编号，响应丢失时缺少客户端已知的防重依据。不应重发。一次新的主动生成使用新编号。

错误响应保留 `error`、`message`、`retryable`，可附 stage、request_id 和净化后的原生 node_errors。HTTP 200 的校验结果也可能 valid=false。`elapsed_seconds` 是自请求登记至已知结束或当前的时间，含排队和等待。未测量的外部进度和时间不作推断。

|错误或状态|处理|
|---|---|
|`api_ip_denied`、`source_denied`|403。当前网络与绑定不同或来源未获准。恢复原网络或请管理员重置，禁止自动更新|
|`api_device_denied`、`device_unapproved`、`api_device_unverified`|证书缺失、设备不同、登记失效或缺少受管证明。禁止降级或重复登录|
|`api_ineligible`、`api_key_revoked`、`invalid_api_key`、`account_restricted`|停止调用，核实员工、账号和登记状态|
|`PROGRAMMATIC_API_DISABLED`、`api_prompt_paused`|全局关闭程序访问，或仅禁止新增提交。暂停时按原编号查询和下载|
|`api_inflight_limit`、`request_rate`、`uploads_limit`、`streams_limit`|429。遵守 Retry-After。已提交或存在不确定性时先核对。Worker 返回的 `queue_full` 已占用该编号，保留拒绝结果|
|`canvas_format`、`workflow_validation_failed`、`invalid_media`、`image_dimensions`、`too_large`|检查格式、错误节点、原生错误类型、媒体引用和限制|
|`waiting_external`、`waiting_disk`、`resuming`|仍是原任务，等待调度器推进，不重新提交|
|`processing`、`handoff`、`reconciliation_required`、`service_unavailable`|按原请求核对。即使标为 failed，若需核对，优先查原厂受理、结果和交付证据。禁止重新生成代替下载|

---

## 220 等历史入口的既有约定（不适用于 114）

本文供员工和客户端开发者使用。通过统一 HTTPS 网关和独立 API Key 完成素材上传、工作流提交、状态查询和结果下载。提交工作流可能产生费用。

## 员工首次获取 API Key

1. 在实际运行程序的电脑上，用普通员工账号登录 `http://172.16.4.220:8180/` 至 `http://172.16.4.220:8183/` 任一可用网页。使用已登记的浏览器，点击「申请 API」。
2. 核对新标签页的地址，例如 `https://172.16.4.220:8444/apply/8180`。页面自动显示账号、来源 IP 和入口端口。只填 Google 身份验证器中的 **6 位动态码**，点击「提交申请」。若刚用动态码登录，请等下一组。遇到证书警告请停止并联系管理员。
3. 系统自动批准并签发。点击「复制密钥」，立即存入安全存储，确认已保存再关闭。员工页只显示一次完整密钥，刷新后只能看到标识。遗失、网络中断或换 IP 时联系管理员核对，请勿反复申请。

每个普通账号首次申请默认开通上传、提交、查询本人任务、读取本人历史和下载本人结果。账号限制、全局开关和调度额度仍然生效。已签发过的账号不能通过换端口重复领新密钥。管理员账号不能申请员工密钥。

| 场景 | 地址与用途 |
|---|---|
| 员工申请 | `https://172.16.4.220:8444/apply/原端口`，由网页按钮自动打开 |
| 管理员查看和管理 | `https://172.16.4.220:8444/` → API 密钥。管理员可用新的动态码查看当前托管密钥，轮换后旧值失效，撤销后不可恢复 |
| **所有程序调用** | **`https://172.16.4.220:8443`**，例如 `POST https://172.16.4.220:8443/am/api/prompt` |

服务端记录申请连接的来源 IP、入口端口、系统、浏览器和登记编号。代理或 NAT 可能让多人显示同一 IP。浏览器信息不能证明物理机器身份。Bearer 密钥仅可发送到 `https://172.16.4.220:8443`。

## 调用约定

- 业务请求统一携带 `Authorization: Bearer <COMFY_API_KEY>`，包括轮询和下载。`GET /healthz` 是匿名健康检查。程序不调用网页登录接口，不使用网页 JWT、Cookie、`X-AM-Web-Grant` 或代理证明头。
- 默认绑定申请时的来源 IP 和入口端口，网关负责内部转发。即使从 8183 申请，程序仍只配置 8443。更换办公网络时先请管理员核对来源 IP。
- 禁用自动重定向并核验服务端证书。禁止回退到 HTTP 或关闭 TLS 校验。浏览器信任与 Python 证书配置相互独立。管理员分发的 CA 证书 SHA-256 指纹为 `36386B035A8BDDDD6443D0026229AD71D8EDD7F550E80DCCB0D47DF2DCF449F7`。
- 不向编程助手发送完整密钥或密码，不在日志、URL、源码或工作流中保存凭据。提交工作流可能产生费用。成功后立即保存 `prompt_id`。超时、断线或收到未知 5xx 时先查任务记录，避免重复计费。

| 参数 | 用途 |
|---|---|
| `COMFY_BASE` | 可省略，默认 `https://172.16.4.220:8443`，不带接口路径 |
| `COMFY_CA` | CA 公钥证书文件路径。默认查找 `ComfyUI-220-CA.crt` |
| `COMFY_API_KEY` | 申请成功后复制的完整密钥。自动化时由安全存储注入当前进程，交互运行时可在终端隐藏输入 |
| `COMFY_WORKFLOW` | 下方示例的工作流文件，默认 `workflow.json` |

只验证授权时使用 `GET /api/jobs?limit=1&offset=0`，成功应返回 HTTP 200 和 `jobs` 数组。同一账号的多个进程共享频率和并发限制。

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

取消任务请回到原 ComfyUI 网页。以上频率为默认值，以服务端返回的限制为准。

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

使用 Python 3.10 或更新版本，运行 `python -m pip install requests`。通过可信渠道取得 `ComfyUI-220-CA.crt` 公共证书，核对上述指纹后放到工作目录，或将 `COMFY_CA` 设置为文件绝对路径。无需客户端证书或私钥。将下方公共代码复制到一个 Python 文件中，再按需追加连接检查或 A、B 其中一个工作流示例。无需安装专用客户端。

```python
import re
import json
import mimetypes
import time
import os
from pathlib import Path
import requests

BASE = os.getenv('COMFY_BASE', 'https://172.16.4.220:8443').rstrip('/')
if BASE != 'https://172.16.4.220:8443':
    raise ValueError('请使用公司统一的 8443 HTTPS 网关')
workflow = Path(os.getenv('COMFY_WORKFLOW', 'workflow.json'))
folder = workflow.parent
ca = Path(os.getenv('COMFY_CA', 'ComfyUI-220-CA.crt')).expanduser()
if not ca.is_file():
    raise FileNotFoundError('请设置 COMFY_CA 或将 CA 证书放到工作目录')
session = requests.Session()
session.trust_env = False
session.verify = str(ca.resolve())
from getpass import getpass
key = os.getenv('COMFY_API_KEY') or getpass('API Key（输入隐藏）: ')
if not re.fullmatch(r'am_live_[a-f0-9]{24}\.[A-Za-z0-9_-]{43}', key):
    raise ValueError('请使用有效的独立 API Key')
headers = {'Authorization': 'Bearer ' + key}

def call(method, path, **kwargs):
    r = session.request(method, BASE + path, headers={} if path == '/healthz' else headers, timeout=(10, 130),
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
    with session.get(BASE + '/view', params=params, headers=headers, stream=True,
                      allow_redirects=False, timeout=(10, 130)) as r:
        if r.status_code != 200 or 'text/html' in r.headers.get('Content-Type', ''):
            raise RuntimeError('下载失败', r.status_code, r.headers.get('Retry-After'))
        with Path(target).open('xb') as f:
            for chunk in r.iter_content(256 * 1024):
                f.write(chunk)
```

## 只验证连接和密钥（不提交任务）

把以下代码追加到公共代码末尾并运行。两项通过后即可接入。不要同时追加工作流示例。

```python
health = call('GET', '/healthz')
if health.get('status') != 'ok':
    raise RuntimeError('网关状态异常')
reply = call('GET', '/api/jobs?limit=1&offset=0')
if not isinstance(reply.get('jobs'), list):
    raise RuntimeError('任务列表格式异常')
print('HTTPS 网关与 API Key 验证通过')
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
| TLS 握手失败 | 可能没有 HTTP 响应 | 检查系统时间、8443 地址、CA 文件及证书有效期，保留证书校验 |
| 401 | `invalid_api_key`、`api_key_revoked` | 核对密钥是否完整、已轮换或已撤销。不要自动登录或重复提交 |
| 403 | `https_required`、`api_device_denied` | 核对 8443 网关地址及自动签发的网关密钥 |
| 403 | `api_ip_denied`、`api_port_denied`、`api_scope_denied` | 核对实际出口 IP、授权端口和本次操作的密钥权限 |
| 403 | `api_inactive`、`api_expired` | 凭据停用或过期，停止调用并报告错误码 |
| 403 | `PROGRAMMATIC_API_DISABLED`、`api_prompt_paused` | 程序访问或新提交已暂停，停止调用并报告错误码 |
| 409 | 以接口响应为准 | 核对账号端口冲突 |
| 403 | `api_bearer_required`、`web_authorization_required` | 使用 8443 网关、独立 API Key 和 `/am/api/prompt`，禁用 `/prompt`、`/api/prompt`，不传 `X-AM-Web-Grant` |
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
| 503 | `api_isolation_unavailable`、`security_or_storage_unavailable` | 服务暂不可用，保留请求 ID，停止提交 |
| 503 | `api_globally_disabled`、`api_resource_monitor_unavailable` | API 暂停或监控不可用 |
| 507 | `api_disk_space_low`、`api_disk_reservation_failed` | 磁盘余量或预留空间不足 |
| 节点错误 | `提示词缺少引用` | 补齐已连接图片的 `@image_N` |
