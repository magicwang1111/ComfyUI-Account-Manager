# ComfyUI 普通账号直连 API 请求规范

适用范围为已加载本版 Account Manager 的实例。更新文件后需要重启各实例才能完整生效。混合版本期间旧端口可能仍使用旧错误码和限制。示例以 220 默认配置为准，容量单位 MiB = 1,048,576 字节。

## 1. 登录和鉴权

使用服务提供的 HTTPS 地址作为 `BASE`，选择一个入口并保持不变。不要在日志、URL 或工单中记录密码、Cookie 和 JWT。普通用户使用登录返回的 JWT，无需另外申请 API Key。

| 请求 | 内容 | 成功响应 |
|---|---|---|
| `POST /login` | `application/x-www-form-urlencoded`，字段 `username`、`password` | `jwt_token`、`user_settings_id`、`message` |
| `GET /am/access` | 查询当前账号端口状态 | 端口授权状态 |
| `GET /am/uploads/limits` | 查询单文件上限 | `{"image":3145728,"video":15728640}`，单位字节 |

后续请求使用 `Authorization: Bearer <jwt_token>`。上传仅带 Cookie 不足以获得直连权限。不要发送编辑器专用的 `X-AM-Web-Grant`。账号端口冲突可能返回 409，先检查当前使用的端口，避免自动切换或跨端口重试。

普通账号的 Bearer 凭证不能直接提交 `POST /prompt` 或 `/api/prompt`，会返回 403 `web_authorization_required`。请在编辑器中提交工作流。上传本身不会发起生成或计费。内部任务、Agent 授权会话与签名转发接口不属于本规范。

## 2. 上传一张图片或一段视频

`POST /upload/image` 或 `POST /api/upload/image`。图片和视频使用相同接口，字段名都为 `image`。使用 `multipart/form-data`，由客户端生成边界和 `Content-Length`，不要使用未知长度或压缩请求体。

| 字段 | 说明 |
|---|---|
| `image` | 必填，一个文件，保留真实文件名、扩展名及 MIME 类型 |
| `type` | 使用 `input` |
| `subfolder` | 可选，输入目录下的相对路径 |
| `overwrite` | 建议省略，避免覆盖已有素材 |

整个表单最多 16 MiB，最多 16 个表单部分。单张图片默认 3 MiB，宽高各 256 至 5760 像素，直连还限制总像素默认 1600 万。支持 PNG、JPEG、WEBP、BMP、GIF，AVIF 取决于环境。视频最多 15 MiB，长边最多 1024 像素，每秒最多 24 帧，建议使用 H.264/AAC 的 MP4。直连客户端上传前自行压缩。网页使用编辑器压缩策略。

保存成功后请保留服务器返回的 `name`、`subfolder` 和 `type`，可能发生重命名。

### Python 示例

从环境读取 `COMFY_BASE`、`COMFY_USER`、`COMFY_PASSWORD` 和 `COMFY_FILE`。使用 `requests`，仅执行一次上传。请不要打印完整登录响应。

```python
import mimetypes
import os
from pathlib import Path
import requests

base = os.environ['COMFY_BASE'].rstrip('/')
file = Path(os.environ['COMFY_FILE'])
auth = requests.post(base + '/login', data={
    'username': os.environ['COMFY_USER'], 'password': os.environ['COMFY_PASSWORD']
}, timeout=15, allow_redirects=False)
auth.raise_for_status()
headers = {'Authorization': 'Bearer ' + auth.json()['jwt_token']}
limits = requests.get(base + '/am/uploads/limits', headers=headers, timeout=10)
limits.raise_for_status()
mime = mimetypes.guess_type(file.name)[0] or 'application/octet-stream'
kind = mime.split('/')[0]
if kind not in ('image', 'video') or file.stat().st_size > limits.json()[kind]:
    raise ValueError('检查素材类型或先压缩素材')
with file.open('rb') as stream:
    response = requests.post(base + '/upload/image', headers=headers,
        files={'image': (file.name, stream, mime)}, data={'type': 'input'},
        timeout=(10, 130), allow_redirects=False)
if response.status_code == 200:
    print(response.json())
else:
    print(response.status_code, response.headers.get('Retry-After'), response.text[:500])
```

## 3. 查询、下载和取消

| 请求 | 参数和返回 |
|---|---|
| `GET /api/jobs?limit=20&offset=0` | `jobs` 与 `pagination`，后者含 `offset`、`limit`、`total`、`has_more`。直连只检索近期 1020 条历史及当前队列 |
| `GET /api/jobs/{job_id}` | 单个任务。常见状态包括 `pending`、`in_progress`、`completed`、`failed`、`cancelled` |
| `GET /history/{prompt_id}` | 查询指定任务历史及输出文件信息 |
| `GET /history?max_items=20` | 历史列表，必填 `max_items` |
| `GET /api/assets?limit=20` | 启用素材库时可用，必填 `limit` |
| `GET /llm/agent-tasks?summary=1` | 启用 Agent 时可用，以响应的 `next` 作为下一页 `before` |
| `GET /view?filename=...&subfolder=...&type=output` | 对返回的文件名和子目录进行 URL 编码，下载原文件。支持原生文件响应的 Range 请求 |
| `POST /api/jobs/{job_id}/cancel` | 返回 `{"cancelled":true}` 或 `{"cancelled":false}`，后者可能表示已结束或不存在 |

列表 `limit` 或 `max_items` 取 1 至 20，`offset` 取 0 至 1000。直连不提供在线转码和通道预览。请下载原文件后本地处理。查看已有结果、取消任务仍受原有归属校验。

## 4. 共享限流和网页优先

同一账号跨端口、令牌和客户端共享额度。所有直连账号共用全机通道。没有每日次数、每日流量或累计存储配额。

| 操作 | 单账号默认值 | 全机默认值 |
|---|---|---|
| 上传 | 每 60 秒一次，同时 1 个 | 滚动 60 秒 3 次，同时 1 个 |
| 状态和上限查询 | 共用 5 秒一次 | 与列表共用每秒 5 次 |
| 列表查询 | 共用 15 秒一次 | 与状态共用每秒 5 次 |
| 下载 | 1 个，最多 5 MiB/s | 2 个，共 10 MiB/s，按配置槽位均分 |
| 已授权的交付重试 | 每 60 秒一次，最多运行 1 个、等待 1 个 | 最多运行 2 个、等待 2 个，重型处理默认只放行 1 个 |

上传间隔从获准开始接收时计算，后续文件不合格、超时或复查被拒仍占用该次间隔。重复违反账号频率或并发限制会触发冷却。共享通道繁忙和机器过载不属于个人违规。

默认有网页任务排队、网页正在上传、优先任务运行数达到 4 或空闲 Worker 不超过 3 时，暂停新增直连上传、列表、下载和受控重试。已接收的素材会在启动检查前再次判断。直连交付重试调度让位于网页。状态查询有独立通道，管理员暂停、账号冷却和查询频率限制仍然适用。

220 的 Linux 实例共用一个采样进程，每约 1 秒采样。其他端口从 `/dev/shm` 读取原子更新的快照。采样进程退出后其他端口自动接管。监控失效期间拒绝新增高消耗直连请求。磁盘暂停标志写入共享数据库，恢复计时保存在采样进程内，接管后重新观察。

默认 CPU ≥ 40% 连续 3 秒才暂停，达到 65% 立即暂停。按采样覆盖的时间累计，降至持续超标线以下重新计时。可用内存 ≤ 12 GiB、实际剩余减去未落盘预留 ≤ 100 GiB、磁盘忙碌 ≥ 30%、IO PSI some avg10 ≥ 8%、一分钟负载 ≥ 8 任一触发保护。还要预留上传副本和检查进程内存。监控缺失或达到 4 秒未更新时拒绝新增高消耗操作。恢复需连续稳定，默认观察 20 秒。全机紧急保护会暂停新执行，保留已有任务恢复路径。

磁盘忙碌率上限为 30%，后台可调低，旧配置高于 30% 时自动按 30% 执行。采样触发后，所有端口暂停新增直连上传、下载、列表查询和交付重试。正在接收的直连素材按块停止并返回 503，已开始发送的文件在分块边界暂停，长时间等待可能使客户端超时。短时波动在忙碌率连续低于 20% 满 5 秒后解除磁盘保护。连续超标 3 秒、单次达到 60% 或暂停期间采样失去连续性，改用 20 秒长观察期，本轮不再降级。恢复线取后台配置上限与暂停线的 70% 中较低者，回升至恢复线就从头计时。磁盘与其他资源分别计时，仍有其他保护时继续拒绝。轮询和取消仍按原规则处理。网页不受这条直连阈值限制。

## 5. Gemini 图文视频复合请求

每个内联素材的 Base64 大小按 `4 * ((原始字节数 + 2) // 3)` 估算。按同一次模型调用中实际引用次数累加，再计入提示词和 JSON 开销。工作流预检的默认内联预算为 16 MiB 减 256 KiB 再扣提示词。建议编码素材合计控制在 15 MiB 以内，混合图片时视频先压到 10 MiB 以下，继续按总预算缩小。模型节点可能重新编码，最终以发送前实际请求体和供应商校验为准。工作流超限可能返回 413，原生错误对象的 `error.type` 为 `inline_media_too_large` 或 `inline_video_too_large`。

## 6. 错误和重试

以下是直连保护层的典型拒绝。`request_id` 用于反馈问题，`retry_after` 单位为秒。等待时间是最早重试建议，不能保证通道届时一定空闲。

```json
{
  "success": false,
  "error": "api_global_upload_busy",
  "message": "全机 API 上传通道已满。",
  "retryable": true,
  "retry_after": 30,
  "request_id": "例示请求编号"
}
```

| HTTP | 错误码 | 处理方式 |
|---|---|---|
| 400 / 411 / 415 | `invalid_pagination`、`api_preview_disabled`、`content_length_required`、`invalid_upload_form` | 修正参数、上传方式或使用原文件 |
| 401 / 403 | 登录失效、`web_authorization_required`、`api_user_disabled` | 重新认证、通过网页执行或联系管理员 |
| 408 | `upload_timeout` | 核实文件是否已保存，不要盲目重复上传 |
| 413 | `image_too_large`、`video_too_large`、`request_body_too_large` | 压缩后再提交 |
| 422 | `image_pixels_exceeded`、`image_limit_exceeded`、`video_limit_exceeded`、`invalid_image_metadata`、`invalid_video_metadata`、`invalid_upload_form` | 调整像素、帧率、格式或文件数 |
| 429 | `api_user_rate_limited`、`api_user_upload_busy`、`api_task_rate_limited`、`api_user_poll_limited`、`api_user_download_limited`、`api_user_cooldown` | 等待个人间隔或冷却结束 |
| 429 | `api_global_rate_limited`、`api_global_upload_busy`、`api_global_poll_limited`、`api_global_download_busy` | 多用户共享通道已满，延迟并加入随机抖动 |
| 429 | `api_user_queue_full`、`api_global_queue_full`、`api_user_concurrency_exceeded`、`api_global_concurrency_exceeded` | 等待已接任务完成 |
| 503 | `api_web_priority`、`api_web_queue_active`、`api_web_capacity_reserved`、`api_processing_busy` | 等待网页释放资源 |
| 503 | `api_cpu_busy`、`api_system_overloaded`、`api_memory_low`、`api_disk_io_busy`、`api_recovery_pending` | 服务器处于保护期 |
| 503 | `api_globally_disabled`、`api_resource_monitor_unavailable`、`api_probe_unavailable` | 按响应等待或联系管理员 |
| 507 | `api_disk_space_low`、`api_disk_reservation_failed` | 可分配空间不足，等待恢复或联系管理员 |

只在明确拒绝且 `retryable` 为真时自动重试。遵守 `Retry-After` 和 `retry_after` 的较大值，加入随机等待并设置重试上限。超时、断线和不明确的 5xx 不说明写操作失败，先核实上传或任务记录，尤其不要重复提交付费生成。旧版、鉴权、素材库、代理和插件可能返回自己的错误对象或非 JSON 内容，客户端需兼容 `error.type`、文本和 HTTP 状态码。

## 7. 管理员操作

进入 8191 管理工作台左侧「API 管理」（`/#api-management`）。资源保护区显示 17 项配置的默认值和范围。网页等待数达到阈值即暂停（默认 1 个，可设 1–128 个），监控数据失效时间默认 4 秒（可设 2–30 秒）。磁盘 IO 忙碌率最高 30%，短时 IO 恢复观察可设 1–60 秒，实际不超过持续压力的观察时间（1–600 秒）。CPU 连续超标和 IO 持续判定可各设 1–5 秒。CPU 紧急线独立生效，即使设得低于持续超标线也立即生效。

可暂停或恢复全局和单个账号、设置个人最短上传间隔、解除冷却、调整阈值、查看流量与最近拒绝快照。重复拒绝会合并，统计只用于诊断。网页授权、管理员及可信服务沿用原有权限。普通直连仅开放已有能力。

### 网页运行、上传与查询

单次 Run 在批次数为 1、未启用自动排队且成功入队时通常产生一个 `prompt_id`。工作流提交、一次性网页授权、素材上传和轮询是不同请求。批次数大于 1 时可以提交多个任务，单个任务也可能有多个输出。管理页按网页授权的 `/prompt` 成功响应统计任务，单独统计状态与列表查询及网页上传。各端口的任务和查询以最近 60 秒的内存数据聚合，约每 5 秒更新，进程重启会清空对应统计。仅作为运维参考。

网页身份通过有效登录和端口绑定的编辑器凭据识别。上传、提交还要求当前编辑器连接的一次性授权。同一端口在签名密钥不变时支持跨重启识别。首次从旧版升级后，已打开的页面可能需要刷新一次。正常网页请求不进入直连资源门控，仍遵守文件校验、任务调度和全机紧急保护。拒绝日志里的直连判定无法证明客户端是否为真人或脚本。

「网页上传观察与账号保护」仅提示复核同一账号近 60 秒上传达到 10 次或同时上传达到 3 个的情况。批量选图也可能符合条件。管理员可为单个普通账号设置独立网页上传上限，0 关闭，1–600 表示每 60 秒最多允许开始的上传请求数，跨端口共享。超限返回 429 `web_account_upload_limited` 与 `Retry-After`。共享计数库不可用时保留原有网页优先放行行为。无头浏览器也能运行编辑器，不能依赖浏览器标识证明用户真实意图。

### 诊断与数据范围

「最近拒绝原因与资源快照」展示直连准入拒绝与上传中途资源保护。相同账号、错误码按自然分钟合并，保存首末快照和峰值。命中缓存、请求格式错误或数据库不可写时可能没有独立记录。旧记录无法补齐端口和来源。错误码表示优先返回的原因，详情列出采样同时达到的资源阈值。恢复稳定时间截至采样时刻，不保证固定时间后放行。

磁盘速率和延迟取设备计数器的差值，队列深度由加权 IO 时间计算，PSI 为主机 IO 等待压力。约每秒采样，15 分钟趋势按 10 秒取峰值。采样进程约每 5 秒读取一次进程 IO，最多 1500 个进程，扫描预算约 120 毫秒。进程和可写媒体类型只作关联线索，短任务可能未被采到。诊断不保存命令行、文件路径、查询参数或认证凭据。锁等待按端口统计账号租约库的写事务申请时间，无法代表系统所有数据库的锁等待。各端口健康信息按进程启动累计，停止更新 20 秒后移出列表。

220 默认用 systemd 临时服务隔离直连文件元数据检查，每个检查进程默认 CPU 2 核、内存 4 GiB、读 20 MiB/s、写 10 MiB/s。该配额只作用于检查子进程。共享 Worker、上传接收、文件保存和第三方插件不在该 cgroup 内。交付写入节流适用于接入检查点存储钩子的路径。上线后应逐端口确认采样、网页授权、直连拒绝和下载，检查无误后再放量。

## 监控器的来源统计

8191「运行记录」按首次提交来源筛选。每个任务 ID 统计一次，CSV 的 `request_source` 为首次提交来源，`retry_source` 为最近一次交付重试来源，空白表示没有记录。一次普通单批 Run 成功入队通常产生一个任务 ID。上传、预览、查询和授权不会增加运行次数。素材上传监控单独保存上传来源，沿用已有保留期限。

| 值 | 含义 |
|---|---|
| `web` | 网页授权或已验证的编辑器会话，不能证明真人点击 |
| `api` | 明确的直连接口请求，不能说明该账号是否使用自动化 |
| `internal` | 已认证的内部服务 |
| `unknown` | 证据不足或历史记录缺少来源 |

管理员保留 API 限流豁免，提交、上传、查询、下载和交付重试仍参与来源统计。管理员网页可在同源登录会话与在线编辑器连接匹配时续签页面标识。无法确认来源的请求仍显示为「待确认」，不会因管理员身份自动归入网页。

实例卡片展示近 60 秒已分类的入口业务请求和最近 12 条明细，按接收端口计数，重启后重新采样。任务按执行端口显示。入口数包含查询等请求，与成功入队数不同。工作流内调用云端 API 不会改变提交来源。来源仅用于观察，不改变权限和限流策略。
