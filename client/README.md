# 公司 ComfyUI 客户端 0.3.3

请按 114 员工网页选择工具。Mac Python 版待实体设备验证，原生版须另行签名、公证。

## 员工只需开通一次

在已登记的 Windows 或 Mac 上登录画布。点「申请 API」，输入新的六位 Google 动态码，点「验证并开通」。点击「复制给 AI 的说明」，粘贴给同一台电脑上的 Codex 或 Claude Code 并发送。由 AI 按说明获取和核验工具、激活并检查连接。无需手动下载。遇到系统权限提示时，核实来源后再决定。不要发送密钥或验证码。

首次领取和确认限 2 小时。中途关闭页面，在原机原网络重新打开「API 访问」，检查原授权。过期后重新验证。日常使用无需重新领取。遇到设备、IP 变更或系统拦截，请联系管理员。

## 管理员准备

Windows 使用已有 Python 3.10+ 和 Windows PowerShell 5.1，解压目录下以 `python -E -s -B -m comfy_am.cli` 代替 `comfy-am`。Mac 按页面选择版本。Python 版用本机 Python 3.10+ 直接运行已校验的 `python3 -I -S -B "ZIP绝对路径" status --json`，不解压。SDK 导入该 ZIP 内模块后使用 `ComfyClient.from_mac_keychain()`。只使用系统 curl 和登录钥匙串，系统可能会请求权限。通用解释器的钥匙串访问隔离弱于签名应用。签名版使用[免安装版](macos/README.md)，统一签名和发布，内置命令行、运行环境和共用 Skill。请保留解压后的应用，无需在员工电脑安装 Python 或设置 PATH。网页和模型不接收密钥。网关设置 `AM114_PERSIST_PICKUP=1` 并由 systemd 单独注入 `employee-pickup.key`（独立 Fernet 密钥）时，新申请可以跨重启领取。缺失或损坏时阻止该配置启动。不要复用登录、TOTP 或代理密钥。未启用时仍使用进程临时密钥。回退先暂停新单，恢复对应网关版本、客户端包和 systemd 配置，保留业务库，旧进程票据需重新验证。已保存的凭据可在原窗口内用 `comfy-am status` 确认。

Mac 遇到身份枚举为零时，在验证码页面复制设备自检说明。按登记编号用系统 curl 向 114 做真实 mTLS 自检。工具内的 `device-check --asset <编号> --sha256 <完整指纹> --json` 不领取凭据。

## 命令行

以下为开发者示例。Mac 免安装版中 `comfy-am` 指已核验应用内的 `Contents/MacOS/comfy-am`。例如在当前终端会话使用 `alias comfy-am='"$HOME/Downloads/Comfy AM.app/Contents/MacOS/comfy-am"'`，文件移动后改用实际路径。需要直接导入 Python SDK 时，在已有 Python 3.10+ 环境中将已验签应用的 `Contents/Resources` 放入模块搜索路径，使用 `-B` 避免在签名包内写入缓存。所有业务命令都可加 `--json`，stdout 为 UTF-8 JSON。退出码 0 表示成功，2 表示输入、授权或连接错误，3 表示校验或批次有未完成项，4 表示有请求号的异常，需查原请求。查看 `ok`、`data` 或 `error`、`message`，业务命令参数见 `--help`。

```sh
comfy-am status --json
comfy-am whoami --json
comfy-am capabilities --json
comfy-am nodes list --json
comfy-am nodes search video --json
comfy-am nodes info LoadImage EmptyImage PreviewImage --json
comfy-am uploads --json
comfy-am upload '素材/商品 1.png' --json
comfy-am workflow inspect './employee-preview.json' --json
comfy-am workflow validate './employee-preview.json' --json
```

只有在获准执行后运行以下无付费示例。保留输出中的两个编号。网络断开时先执行 `jobs pending`，按编号核对，禁止直接重跑提交脚本。

```sh
comfy-am submit './employee-preview.json' --json
# 将下方 PROMPT_ID 换成这次提交返回的 prompt_id
comfy-am jobs get PROMPT_ID --json
comfy-am jobs wait PROMPT_ID --json
comfy-am jobs outputs PROMPT_ID --json
comfy-am download PROMPT_ID --output './结果' --json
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

```sh
comfy-am batch 图.json --folder '商品素材' --node 12 --output '结果/第一轮' --max-inflight 2 --json
comfy-am batch 图.json --folder '商品素材' --node 12 --output '结果/第一轮' --max-inflight 2 --resume --json
```

SDK 对应 `batch(c, flow, folder, output, '12', maximum=2, resume=True)`，首次使用省略 `resume`。清单记录源文件摘要、工作流摘要、请求号、任务号、引用、下载路径和状态。已完成文件跳过，缺失时只重新下载。`deferred` 表示明确停在入队前，恢复时使用原引用和编号。`sending` 只按原编号核对。提交响应丢失后，即使查询提示无资格也不能判定提交失败。`jobs recover` 可补录本机缺失记录，缺少原摘要时仅供查询。`reconciliation_required` 表示需核对调度和交付，禁止重发。`uploading` 表示上传中断，需先比对素材，不能猜引用。`failed` 保留失败证据，不自动生成。保留原目录再开新目录才代表新一轮。输入为画布 JSON 时请在 ComfyUI 导出 API Format，工具不会猜测控件值。

## Windows 兼容安装（仅供管理员）

1. 从获批的发布清单获取 Windows 客户端，用公司分发的摘要验证 ZIP，解压到当前用户目录。使用标准 Windows Python 3.10 或更新版，预装 pip、setuptools 65+、wheel、Windows PowerShell 5.1。仅使用受信发行包，不放宽系统脚本执行策略。
2. 在普通用户会话运行 `install.cmd`。该脚本离线安装到当前用户、加入用户 PATH、注册两个只调用固定命令的 URI 处理器。安装新版同样运行该文件。重新打开终端，若仍找不到命令，重新登录 Windows。用 `comfy-am --version` 检查版本。请保留 `%LOCALAPPDATA%\ComfyAM` 下的授权和 SQLite 请求记录。
