# 公司 ComfyUI 客户端 0.1.0

仅用于已开放的 114 员工环境。当前为本地候选，正式入口未开放。请在公司受管 Windows 电脑上使用已有员工证书。系统必须已经信任公司 CA，私钥需受 CNG 不可导出策略保护，证书还须由独立受管设备清单核实。遇到证书告警请停止。macOS 的钥匙串路径尚未验收，当前安装包拒绝使用。

## 首次安装和升级

1. 通过员工画布右下角「API 访问」下载调用工具，用公司分发的摘要验证 ZIP，解压到当前用户目录。使用标准 Windows Python 3.10 或更新版，预装 pip、setuptools 65+、wheel、Windows PowerShell 5.1。仅使用受信发行包，不放宽系统脚本执行策略。
2. 在普通用户会话运行 `install.cmd`。该脚本离线安装到当前用户、加入用户 PATH、注册两个只调用固定命令的 URI 处理器。安装新版同样运行该文件。重新打开终端，若仍找不到命令，重新登录 Windows。用 `comfy-am --version` 检查版本。请保留 `%LOCALAPPDATA%\ComfyAM` 下的授权和 SQLite 请求记录。
3. 已有员工网页登录与 Google Authenticator 绑定可复用。未绑定时先按登录页提示完成绑定。点击「申请 API」，输入一组尚未用于登录的六位动态码，点击「验证并开通」，允许打开调用工具。无表单、明文 Key 或二次申请审批。浏览器不能将设备私钥和凭据安全交给通用脚本，因此安装工具负责选择系统证书和用 DPAPI 保存授权。
4. 等待「API 已开通」，运行 `comfy-am doctor --json`。若浏览器未唤起工具，五分钟内在同一电脑运行 `comfy-am activate`。仅初始化有五分钟窗口，激活成功后不随网页登录退出、程序关闭或重启过期。网关重启时尚未领取的初始化授权会失效。已保存到本机的凭据可在原窗口内用 `comfy-am status` 确认。窗口过期仍未激活时请用新的动态码重新验证。撤销后不能自行改变绑定，换机、换网或证书到期请联系管理员重置，更新员工登记后重新验证。
5. Codex 与 Claude Code 共用 `skills/comfy-am/SKILL.md`。按需把整个 `comfy-am` 子目录复制到当前用户的 `.agents/skills/` 或 `.claude/skills/` 下，更新时同步同一份文件。重启相应工具后，可要求它「用 comfy-am 查现有视频节点，只分析，不提交」。不要让模型读凭据文件。

## 命令行

下列示例在 PowerShell 运行。所有业务命令都可加 `--json`，stdout 为 UTF-8 JSON。退出码 0 表示成功，2 表示输入、授权或连接错误，3 表示校验或批次有未完成项，4 表示有请求号的异常，需查原请求。查看 `ok`、`data` 或 `error`、`message`，业务命令参数见 `--help`。

```powershell
comfy-am status --json
comfy-am whoami --json
comfy-am capabilities --json
comfy-am nodes list --json
comfy-am nodes search video --json
comfy-am nodes info LoadImage EmptyImage PreviewImage --json
comfy-am uploads --json
comfy-am upload 'D:\素材\商品 1.png' --json
comfy-am workflow inspect '.\employee-preview.json' --json
comfy-am workflow validate '.\employee-preview.json' --json
```

只有在获准执行后运行以下无付费示例。保留输出中的两个编号。网络断开时先执行 `jobs pending`，按编号核对，禁止直接重跑提交脚本。

```powershell
$run = [guid]::NewGuid().ToString('N')
$reply = comfy-am submit '.\employee-preview.json' --request-id $run --json | ConvertFrom-Json
if (-not $reply.ok) { throw "请核对 $run" }
$job = $reply.data.prompt_id
comfy-am jobs get $job --json
comfy-am jobs wait $job --json
comfy-am jobs outputs $job --json
comfy-am download $job --output '.\结果' --json
```

其他命令包括 `jobs list`、`jobs history PROMPT_ID`、`jobs get ID1 ID2`、`jobs pending`、`jobs recover REQUEST_ID`、`jobs cancel PROMPT_ID`。仅能安全取消自己的首次排队 API 任务。上传 PNG 遮罩用 `upload mask.png --mask-for 原图引用`，尺寸须相等。已有视频下载失败时，按原任务号再次下载。

## Python

```python
from comfy_am import ComfyClient, APIError
from comfy_am.batch import batch

c = ComfyClient.from_local_auth()
print(c.doctor())
print(c.get_nodes(['EmptyImage', 'PreviewImage']))
flow = c.load_workflow('employee-preview.json')
report = c.validate(flow)
if not report.valid:
    raise SystemExit(report.errors)
# 以下调用会真正入队，只在已授权时运行
try:
    job = c.submit(flow)
    print(job.request_id, job.prompt_id)
    print(job.wait().download_all('结果'))
except APIError as error:
    print(error.data)
```

`c.me()`、`c.capabilities()`、`c.list_nodes()`、`c.search_nodes('video')`、`c.get_node_info('LoadImage')` 读取真实数据。`c.upload(path).reference` 可写入实际图片输入，`c.upload_mask(path, original)` 使用原图描述。原 JSON 带 `partial_execution_targets` 等字段时保留外层，编辑 `flow['prompt']`。`c.jobs()`、`c.statuses(ids)`、`c.history(pid)` 查询，`c.pending()` 返回本地未结束记录，`c.recover(rid)` 按服务端持久记录取回 Job。`job.outputs()` 枚举文件，`job.cancel()` 仅请求安全取消。

## 批次与恢复

先核实图片节点 ID、模板、素材目录和本批授权。每个业务运行使用独立空输出目录。一次只用一个进程写清单。以下示例把图片节点 ID 设为 12。

```powershell
comfy-am batch 图.json --folder 'D:\商品素材' --node 12 --output 'D:\结果\第一轮' --max-inflight 2 --json
comfy-am batch 图.json --folder 'D:\商品素材' --node 12 --output 'D:\结果\第一轮' --max-inflight 2 --resume --json
```

SDK 对应 `batch(c, flow, folder, output, '12', maximum=2, resume=True)`，首次使用省略 `resume`。清单记录源文件摘要、工作流摘要、请求号、任务号、引用、下载路径和状态。已完成文件跳过，缺失时只重新下载。`deferred` 表示明确停在入队前，恢复时使用原引用和编号。`sending` 只按原编号核对。提交响应丢失后，即使查询提示无资格也不能判定提交失败。`jobs recover` 可补录本机缺失记录，缺少原摘要时仅供查询。`reconciliation_required` 表示需核对调度和交付，禁止重发。`uploading` 表示上传中断，需先比对素材，不能猜引用。`failed` 保留失败证据，不自动生成。保留原目录再开新目录才代表新一轮。输入为画布 JSON 时请在 ComfyUI 导出 API Format，工具不会猜测控件值。
