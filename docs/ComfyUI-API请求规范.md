# ComfyUI API 请求规范

**Windows 与 macOS · 114 员工共享池 · 客户端 0.3.3**

本文供公司员工和客户端开发者使用。通过统一 HTTPS 入口发现节点、上传素材、校验并提交工作流、查询本人任务和下载结果。**执行工作流可能产生费用。**

> 下列资源保护规则对应候选版本，实际开放状态以管理员通知为准。Mac Python 版待实机验收。原生应用仍需签名和公证。请按自己的系统阅读首次使用步骤，再按需查看开发者接口参考。旧环境的地址、证书指纹、手工复制密钥和请求频率不适用于本版。

|场景|操作|
|---|---|
|开通资格|管理员在安全中心为指定普通员工开启「允许申请 API」。通过动态码后自动签发，无需逐单审批。|
|员工申请|用日常已登记的电脑登录 [公司 ComfyUI](https://172.16.4.114/)。普通账号一次只能有一个有效设备授权。|
|程序调用|统一使用 `https://172.16.4.114`，客户端自动完成设备认证和密钥管理。无需选择执行实例。|
|领取与续用|从验证成功起最多 **2 小时** 完成首次激活。开通后长期有效，退出网页、重启客户端无需重新申请。|
|换设备或长期换网|请管理员重置绑定，再重新验证和领取。旧 Key 随重置失效。临时换网可先回到原网络。|

## Windows 员工使用说明

**收到开放通知后使用。** 管理员开通资格后，用已登记的 Windows 电脑操作。需要已有 Python 3.10+ 和 Windows PowerShell 5.1，无需手动下载调用工具。

### 第一次开通

1. **申请 API**　登录 [公司 ComfyUI](https://172.16.4.114/)，点画布右下角缩放工具左侧的「申请 API」。
2. **验证并开通**　输入 Google 身份验证器里的 6 位动态码，点「验证并开通」。刚用过的码请等下一组。
3. **交给本机 AI**　点「复制给 AI 的说明」，粘贴到本机 Codex 或 Claude Code 并发送。请在 **2 小时内** 完成。
4. **确认已开通**　AI 会按说明获取工具、核验并激活。看到「API 已开通」即可使用。重启后无需再申请。

### 以后怎么用

> 用公司 ComfyUI 查询可用的视频生成节点，只查询，不提交任务。

> 读取我的工作流，替换商品图。校验通过后执行一次，将结果保存到「下载」文件夹。

执行工作流可能产生费用。断线后请让 AI 按原请求编号核对，已有结果只需重新下载。

### 遇到问题

- **未开放或已过期**　没有申请按钮时，点「API 访问」查看原因。领取超时请重新验证。
- **设备或网络变化**　回到原设备和原网络，长期变更请联系管理员重置。
- **保护账号**　只粘贴网页生成的说明。不要把动态码、密码或 API Key 发给 AI，不要关闭系统安全检查。

## Mac 员工使用说明

**Mac Python 版**　使用已登记的 Mac，需已有 Python 3.10+ 和能调用钥匙串的系统 curl。无需安装 App。更新后按 ⌘ + Shift + R 刷新。

### 第一次开通

1. **申请 API**　登录 [公司 ComfyUI](https://172.16.4.114/)，点画布右下角缩放工具左侧的「申请 API」。
2. **验证并开通**　输入 Google 身份验证器里的 6 位动态码，点「验证并开通」。曾遇到证书报错，可先点「复制设备自检说明」交给本机 AI，无需动态码。
3. **交给本机 AI**　点「复制给 AI 的说明」，粘贴到本机 Codex 或 Claude Code 并发送。请在 **2 小时内** 完成。
4. **确认已开通**　AI 先向网关验证设备，再核验工具并激活。看到「API 已开通」和最近连接时间即可使用。

### 以后怎么用

> 用公司 ComfyUI 查询可用的视频生成节点，只查询，不提交任务。

> 读取我的工作流，替换商品图。校验通过后执行一次，将结果保存到「下载」文件夹。

执行工作流可能产生费用。断线后请让 AI 按原请求编号核对，已有结果只需重新下载。

### 遇到问题

- **未开放或已过期**　重启后用原账号继续，超过 2 小时请重新验证。
- **设备或网络变化**　请回到原设备和网络。若报 curl 58，先解锁登录钥匙串并核对私钥访问权限，勿反复申请。
- **保护账号**　只粘贴网页生成的说明。不要把动态码、密码或 API Key 发给 AI，不要关闭系统安全检查。

## 开发者接口参考

下文的命令和示例适用于两种系统。只检查授权时运行 `doctor` 或读取 `GET /am/api/me`，不需要提交任务。

### 身份和传输

员工先在已授权设备的登录态页面 `/am/employee` 用新的六位 Google Authenticator 动态码申请。Windows 使用 `apply_windows`，Mac 按页面使用 `apply_mac_python` 或签名版 `apply_mac`，在消费动态码前核对各自发布包。网页不自动下载文件。「复制给 AI 的说明」包含对应平台的入口、公开的 SHA-256 和操作步骤，不包含个人凭据。首次由具备本机文件与命令执行权限的 Codex 或 Claude Code 按说明获取工具。系统或 AI 可能提示确认本机操作。下载不包含凭据，不消耗授权，不延长窗口。本机辅助程序用同一员工证书在同一来源 IP 领取凭据，在 Mac 使用当前用户的本机专用钥匙串项保存，Windows 沿用 DPAPI，随后调用 `/am/api/me` 确认激活。初始化最多 2 小时（7200 秒）。期间可领取同一凭据，首次认证成功即清除领取密文。114 启用独立的领取密钥后，新签发的授权在网关重启后仍可在原窗口内领取。重新登录页面不会延长窗口。旧的进程临时票据、超时或密钥轮换后不可恢复的票据需要新的动态码。已在本地密封的凭据可在剩余窗口内用 `comfy-am status` 确认。已激活的凭据无需按窗口续签。

业务请求由客户端在 TLS 中携带员工证书及唯一的 `Authorization` Bearer 头。禁止凭据参数、浏览器 Cookie、Origin、自动跳转、代理转发、Web Grant、内部端口和自报来源。绑定的是直连 TLS 对端的单个规范化地址。未登记、证书或账号失效、未在受管设备清单中或资格关闭均拒绝访问。现有员工工作区、节点、上传、历史和查看权限仍生效。`POST /prompt` 和 `POST /api/prompt` 不接受程序身份。网页保留已有提交路径。

### 客户端与首次连接

|使用环境|下文 `comfy-am` 对应的实际入口|
|---|---|
|Windows 已安装版|在新开的 PowerShell 中直接用 `comfy-am`。已注册的浏览器协议由网页唤起。|
|Windows 解压版|在已核对来源和 SHA-256 的 `comfy-am.zip` 解压根目录执行 `python -E -s -B -m comfy_am.cli`。保留 `comfy_am` 目录和其中的 `windows.ps1`。解压版不注册浏览器协议。|
|Mac Python 版|直接用 `python3 -I -S -B "已核验的ZIP绝对路径"` 代替 `comfy-am`，不解压。|
|Mac 签名免安装版|使用已核验开发团队签名的应用内置命令。例如 `"$HOME/Downloads/Comfy AM.app/Contents/MacOS/comfy-am"`。请替换为 AI 实际使用的应用路径。|

Mac 自检使用 `GET /am/api/device-check`，直接以系统 curl 携带登记证书和 `X-AM-Install: 1`，禁止请求体、查询参数、重定向、代理、Cookie、Origin 及 Bearer。只在返回 200 并且 `asset` 和 `certificate` 分别与网页提供的编号和完整 SHA-256 相符时继续。`account` 仅用于兼容旧版钥匙串索引。自检只读取当前设备并记录审计，不签发、不领取、不提交。未绑定时不登记 IP，已有绑定时必须匹配。可在输入动态码前点「复制设备自检说明」。验证后的完整说明已经包含自检，无需额外操作。

Mac Python 版按网页指引运行 `device-check --asset <登记编号> --sha256 <登记证书完整摘要> --json`，只保存公开的证书选择信息。随后 `status --json` 核对，待领取且无有效凭据才按说明激活。不能用旧版说明或旧包替代。

首次获取工具用 `GET /am/api/client/windows` 、`GET /am/api/client/mac_python` 或 `GET /am/api/client/mac`。只接受已通过验证、待领取或已开通的本机 mTLS 请求，直连原 IP，携带 `X-AM-Install: 1`，禁止 Cookie、Origin、Bearer、参数及重定向。此入口仅返回通用 ZIP，不能用于业务调用。先比对网页说明中的 SHA-256，存入当前用户专属目录。Python ZIP 直接运行，其余版本解压。Mac 原生应用还需通过签名及 Gatekeeper 校验。系统无法调用员工证书时停止。手动方式保留已安装客户端的唤起和 Mac 申请页的折叠选项。

Windows 解压版和 Mac Python 版只在网页已验证、等待领取时使用 `activate --json`。若客户端已经保存了密钥但确认响应丢失，先用 `status --json` 核对。不要通过 AI 对话传递密码、动态码或密钥。Mac 签名版由应用完成首次领取。两端日常调用均使用已保存的授权。

以下命令按需选用。前三组检查、发现和校验不会创建生成任务。请将示例文件路径、节点类名和编号替换为真实值。

```text
comfy-am doctor --json
comfy-am whoami --json
comfy-am capabilities --json

comfy-am nodes search video --json
comfy-am nodes info LoadImage PreviewImage --json

comfy-am workflow inspect "workflow.json" --json
comfy-am workflow validate "workflow_api.json" --json
```

`doctor` 检查版本、入口、HTTPS、本机授权、设备、来源、资格、提交状态和节点读取。某项没有获取到证据时可为 `null`。`--json` 输出看 `ok`、`data` 或 `error`、`message`。退出码 0 表示成功，2 表示参数或调用错误，3 表示校验不通过或批次未全部完成，4 表示带请求号的异常，需先核对。

### 调用频率与并发

下表说明各项限制。实际以账号生效策略、`GET /am/api/capabilities` 和服务端响应为准。不要把这些数字当成可同时执行的任务数量。

|限制|默认值及建议|
|---|---|
|程序业务请求|按账号和网关进程的分钟窗口计数，默认每分钟 1200 次。列表、详情、节点发现等消耗请求次数。|
|提交和上传|默认每人两次新提交至少间隔 60 秒，两次上传也至少间隔 60 秒。两个计时器独立，上传后可立即提交。多个客户端共用账号名额。|
|上传与流式读取|安全中心、直连资源保护和工作区限制同时生效。直连默认全机同时上传 1 个，每分钟 3 个，同时下载 2 个，每人下载 1 个。|
|排队与运行|在途包括排队、运行和等待外部结果。每人能同时运行几单还取决于账号上限、其他员工、网页预留和健康实例数。网页排队时新单让行，已有订单不抢占。|
|状态与列表|详情和历史共用间隔，默认 5 秒。任务和素材列表共用间隔，默认 15 秒。节点、校验、核对等也占全局查询额度，默认 5 次/秒。|
|API 在途任务|`inflight` 可设为 1 至 7，代码默认 7。任务仍受共享池、账号并发、队列和磁盘保护。批量建议先以 1 个在途任务开始。|
|轮询|SDK 的 `job.wait()` 默认每 5 秒查询，尊重较长的 `retry_after`。默认等候 7200 秒后停止本地等待，任务不会因此取消。|
|限流|HTTP 429 时按 `Retry-After` 退避。提交结果不确定时先核对原编号。不得通过多进程绕过限制。|

遇到 `api_employee_users_full` 表示在途员工人数已满，`api_inflight_limit` 表示本人在途数已满，`api_global_queue_full` 表示排队或总量已满。`api_web_queue_active` 和 `api_web_capacity_reserved` 表示正在为网页让行。`api_resource_monitor_unavailable` 表示未能确认资源状态。已受理请继续按原编号核对。仅在明确收到 `pre_admission=true` 时按退避提示再次尝试原业务，未知结果禁止重发。SDK 0.3.3 读取 `capabilities()` 后在同一客户端内分项限速，只对明确可重试的查询限流最多额外尝试两次。

### 业务接口

|方法与路径|请求与结果|
|---|---|
|`GET /am/api/me`|本人标识、来源、签发时间、Key 和证书尾部摘要、申请资格、设备、IP、查询与提交状态|
|`GET /am/api/capabilities`|查看 `intervals`（秒，`queries` 为全局每秒次数）、`submit`、`inflight`、`upload`、`view`、`history`、`mask` 和校验模式|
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

API Format 请求为 UTF-8 `application/json`，需 Content-Length，最大 4 MiB，不接受请求压缩。把下方示例节点表置于 `prompt` 对象，SDK 可自动包裹。保留 `partial_execution_targets`、`front`、`number` 和现有合法的客户端及工作流元数据。画布 `nodes` 数组不能直接提交，请从原画布导出 API Format。不要将凭据写入节点、元数据或业务编号。

### 图片、视频、音频和遮罩

先读取 `GET /am/uploads/limits`。资源保护启用后图片及遮罩默认 3 MiB、视频默认 15 MiB、音频最多 256 MiB，以接口实际返回的字节数为准。multipart 整体最多额外 16 KiB。每次上传一个文件，保留扩展名，由客户端生成编码边界和 Content-Length。节点自身可能另有限制。

|素材|文件扩展名|网关及工作区检查|
|---|---|---|
|图片|png、jpg、jpeg、webp、bmp、gif|单帧，长边不超过 5760 像素，总像素不超过 `pixels`，默认 16000000，硬上限 16777216。实际格式须与扩展名一致。|
|视频|mp4、mov、webm、mkv、avi|长边不超过 4096 像素，总像素不超过 4096 × 2160，最多 120 fps，估算总帧数不超过 54000。|
|音频|wav、flac、ogg、mp3、m4a、aac、opus|最多 8 声道，采样率不超过 192 kHz。音视频均须通过探测，时长不超过 900 秒，最多 8 条流。|
|遮罩|png|单帧，与原图同尺寸。通过 `client.upload_mask(path, original)` 传入可读原图描述。|

普通上传保留原始字节。服务器会分配独立文件名，同名文件也应使用各自响应中的 `reference`，不要用本地文件名猜测。上传断线时，SDK 只接受唯一新增且下载逐字节相同的文件，否则返回 `upload_unconfirmed`。可用 `comfy-am uploads --json` 核对。下载使用本人历史返回的 `filename`、`type` 和 `subfolder`，预览可能为 `temp`，请及时保存。

### Python 公共代码与无付费示例

使用 Python 3.10 或更新版本。Windows 解压版把示例脚本放在已核验的客户端根目录，与 `comfy_am` 文件夹同级。已安装版直接导入。Mac Python 版请将下面的 ZIP 改为实际核验路径。Mac 签名版请将 resources 改为已验签应用的 Contents/Resources 目录，并使用 `ComfyClient.from_local_auth()`。使用 `python3 -B` 避免写入应用包。仅用内置 CLI 时无需另装 Python。

**检查连接和节点。** 以下代码不会上传或执行工作流。后续示例接在这段代码后使用。

```python
import sys
from pathlib import Path
from uuid import uuid4

if sys.platform == "darwin":
    resources = Path.home() / "Library/Application Support/ComfyAM/client/0.3.3/comfy-am.zip"
    if not resources.is_file():
        raise SystemExit("请检查已核验的 Mac Python 版 ZIP 路径")
    sys.path.insert(0, str(resources))
from comfy_am import APIError, ComfyClient

client = ComfyClient.from_mac_keychain() if sys.platform == "darwin" else ComfyClient.from_local_auth()
checks = client.doctor()
print({k: checks.get(k) for k in ("https", "device_valid", "ip_match", "query", "submit", "nodes")})
print(client.capabilities())
print(client.get_nodes(["EmptyImage", "PreviewImage"])["missing"])
```

**示例 A · 静态检查。** 把下列节点表按 UTF-8 保存为 `workflow_api.json`，也可以使用客户端自带的 `employee-preview.json`。只用原生空白图和预览节点，不调用外部供应商。

```json
{
  "1": {"class_type":"EmptyImage", "inputs":{"width":64,"height":48,"batch_size":1,"color":3377407}},
  "2": {"class_type":"PreviewImage", "inputs":{"images":["1",0]}}
}
```

```python
flow = client.load_workflow("workflow_api.json")
graph = flow.get("prompt", flow)
classes = [node["class_type"] for node in graph.values()]
missing = client.get_nodes(classes)["missing"]
if missing:
    raise SystemExit(("节点未安装或不可见", missing))
report = client.validate(flow)
print(report.valid, report.errors, report.get("unchecked"))
```

**示例 B · 换成本地图片。** 有上传授权时，用下面代码替换示例 A 的 Python 部分。先查真实输入定义。素材上传后用返回的引用连接 `LoadImage` 和 `PreviewImage`。此段只上传和校验。

```python
info = client.get_nodes(["LoadImage", "PreviewImage"])
if info["missing"]:
    raise SystemExit(info["missing"])
image = client.upload(Path("商品 图.jpg"))
flow = {
    "1": {"class_type": "LoadImage", "inputs": {"image": image.reference}},
    "2": {"class_type": "PreviewImage", "inputs": {"images": ["1", 0]}},
}
report = client.validate(flow)
print(report.valid, report.errors, report.get("unchecked"))
```

**执行一次并下载。** 只在获准执行时把下面代码追加到 A 或 B。每次独立生成使用新的目录名。程序中断后按原目录恢复，不要重新执行上传段。请求号文件已存在时此段仅核对原任务。

```python
if not report.valid or not checks.get("submit"):
    raise SystemExit("请检查校验结果和提交权限")
run = Path("结果/第一轮")
run.mkdir(parents=True, exist_ok=True)
record = run / "request_id.txt"
try:
    with record.open("x", encoding="ascii") as f:
        rid = uuid4().hex
        f.write(rid)
    first = True
except FileExistsError:
    rid = record.read_text(encoding="ascii").strip()
    first = False
print("request_id", rid, flush=True)
try:
    job = client.submit(flow, request_id=rid) if first else client.recover(rid)
    print("prompt_id", job.prompt_id, flush=True)
    print(job.wait().download_all(run))
except APIError as exc:
    print(exc.data.get("error"), exc.data.get("message"), exc.data.get("node_errors"), rid)
    raise SystemExit(1)
```

**仅恢复。** 重启后在原工作目录运行公共代码和下面这段。若请求号没有命中或仍待核对，停止并保留记录。已取得任务号时也可以直接查询 `client.job(prompt_id)`、`client.history(prompt_id)`。

```python
run = Path("结果/第一轮")
rid = (run / "request_id.txt").read_text(encoding="ascii").strip()
job = client.recover(rid)
print(job.status())
print(job.wait().download_all(run))
```

### 常用任务命令

`REQUEST_ID` 是本次业务的唯一编号，`PROMPT_ID` 是实际任务编号。将占位符替换为真实值。以下为独立操作，按需选择。执行过 Python 提交示例后，不要再对同一业务执行 `submit`。

|目的|命令|
|---|---|
|上传原件|`comfy-am upload "商品 图.jpg" --json`|
|授权后提交一次|`comfy-am submit "workflow_api.json" --request-id REQUEST_ID --json`|
|列出本地未结束请求|`comfy-am jobs pending --json`|
|按请求号找回任务|`comfy-am jobs recover REQUEST_ID --json`|
|查看任务和错误节点|`comfy-am jobs get PROMPT_ID --json`|
|等候任务结束|`comfy-am jobs wait PROMPT_ID --json`|
|查询实际输出|`comfy-am jobs outputs PROMPT_ID --json`|
|下载或重新下载|`comfy-am download PROMPT_ID --output "结果" --json`|
|尝试取消尚未执行的任务|`comfy-am jobs cancel PROMPT_ID --json`|

### 防重、故障与恢复

SDK 在联网前持久保存独立编号和内容摘要。`Idempotency-Key` 为 1 至 128 位 ASCII，首位字母、数字、下划线或连字符，其余可加点、冒号，不得含 Key 前缀。摘要覆盖排序后的完整 JSON，保留数组顺序。同账号同号同内容返回原任务或 202 processing，不同内容返回 409 `idempotency_conflict`。未带头仍可提交，服务端生成编号，响应丢失时缺少客户端已知的防重依据。不应重发。一次新的主动生成使用新编号。

错误响应保留 `error`、`message`、`retryable`，可附 stage、request_id 和净化后的原生 node_errors。HTTP 200 的校验结果也可能 valid=false。`elapsed_seconds` 是自请求登记至已知结束或当前的时间，含排队和等待。未测量的外部进度和时间不作推断。

|错误或状态|处理|
|---|---|
|`windows_unavailable`、`mac_unavailable`、`mac_python_unavailable`、`mac_missing`|对应系统发布包未就绪或找不到本机应用。核对下载来源，禁止绕过系统检查。|
|`activation_required`、`activation_expired`、`local_auth`|先核实网页状态和本机已有授权。首次领取过期时在原设备重新验证。|
|`mac_keychain`|检查本机登录钥匙串权限，再用 status 核对。不要反复申请。|
|Mac 显示 0 个有效身份|`security find-identity -p ssl-client` 的输出仅用于诊断。系统 curl 与网关的真实双向认证及完整指纹决定结果。使用与网页登录相同的 macOS 用户和登录钥匙串 `login.keychain-db`。|
|`mac_identity_unavailable` / curl 58|检查系统 curl 是否支持钥匙串、当前用户是否允许访问对应私钥。不能用公证书代替。不要导出私钥。|
|`mac_identity_rejected` / `api_device_denied`|证书失效、系统拒绝或与登记不符，请停止操作并联系管理员。|
|`tls_verification_failed` / curl 60|核对系统时钟与公司证书，禁止关闭 HTTPS 验证。|
|`local_device`、`multiple_devices`|没有匹配的有效设备证书或存在多个可选身份。请联系管理员核实。|
|`api_scope_denied`、`cancel_unsafe`|无此操作权限或任务已不适合取消。保留原任务和结果。|
|`invalid_request_id`、`idempotency_conflict`|检查请求号格式和原始提交。409 时核对原任务，禁止用新编号掩盖冲突。|
|`request_not_found`、`pending`、`network_error`|保留请求号和本地记录，稍后复查。404 或断线均不能证明提交未到达。|
|`upload_unconfirmed`|核实素材列表、文件引用和字节内容，再决定是否需要再次上传。|
|`api_ip_denied`、`source_denied`|403。当前网络与绑定不同或来源未获准。恢复原网络或请管理员重置，禁止自动更新|
|`api_device_denied`、`device_unapproved`、`api_device_unverified`|证书缺失、设备不同、登记失效或缺少受管证明。禁止降级或重复登录|
|`api_ineligible`、`api_key_revoked`、`invalid_api_key`、`account_restricted`|停止调用，核实员工、账号和登记状态|
|`maintenance_paused`（423）|系统更新，网页和 API 暂停接收新订单。已受理的任务仍可查询和下载。等待维护提示消失，先核对之前状态不明的请求，禁止自动重提|
|`PROGRAMMATIC_API_DISABLED`、`api_prompt_paused`|全局关闭程序访问，或仅禁止新增提交。暂停时按原编号查询和下载|
|`api_inflight_limit`、`request_rate`、`uploads_limit`、`streams_limit`|429。遵守 Retry-After。已提交或存在不确定性时先核对。Worker 返回的 `queue_full` 已占用该编号，保留拒绝结果|
|`canvas_format`、`workflow_validation_failed`、`invalid_media`、`image_dimensions`、`too_large`|检查格式、错误节点、原生错误类型、媒体引用和限制|
|任务详情 `error_code=tensorlimit`|该节点输入张量超限。查看 `summary` 中的张数、尺寸和大小，按 `suggestion` 缩小批次或降低分辨率。单张已超限时只减张数无效。先核对其他节点是否已有回执，禁止自动重提整个工作流。|
|`waiting_external`、`waiting_disk`、`resuming`|仍是原任务，等待调度器推进，不重新提交|
|`processing`、`handoff`、`reconciliation_required`、`service_unavailable`|按原请求核对。即使标为 failed，若需核对，优先查原厂受理、结果和交付证据。禁止重新生成代替下载|
