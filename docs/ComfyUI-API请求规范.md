# ComfyUI API 使用说明 · Mac

**开放后使用。** 用平时登录公司 ComfyUI 的 Mac 操作。管理员开通资格后，你只需申请一次。

## 第一次开通

1. 登录 [公司 ComfyUI](https://172.16.4.114/)，在画布右下角点击 **申请 API**。
2. 输入 Google 身份验证器中的 **6 位动态码**，点击 **验证并开通**。如果登录时刚用过这组码，等下一组。
3. 打开浏览器自动下载的压缩包，双击 **Comfy AM**。如果已经解压，直接双击应用。看到 **API 已开通** 就完成了。

请保留 Comfy AM。它会把 API Key 存进本机钥匙串。无需安装、运行命令或复制密钥。

## 以后怎么用

首次使用时，在画布的「API 访问」里点击 **复制给 AI 的说明**，粘贴给 Codex 或 Claude Code。以后直接告诉它你想做什么。

> 用公司 ComfyUI 查看有哪些视频生成节点，只查询，不提交任务。

> 读取我提供的工作流，替换商品图片，检查参数，通过后执行一次，把结果下载到「下载」文件夹。

提交工作流可能产生费用。**不要把 API Key、密码或动态码发给 AI 或其他人。**

## 遇到问题

- **没有申请按钮**　打开「API 访问」查看原因。如果显示「API 未开放」，联系管理员开通资格。
- **没下载成功**　在原 Mac 和原网络上，验证后 **2 小时内** 点「继续开通」重新下载。提示过期时重新验证。开通后长期有效，重启无需重新申请。
- **系统拦截、换电脑或换网络**　请停止操作，联系管理员核实。不要关闭系统安全检查。
- **任务断线**　让 AI 用原请求编号查找任务。已有结果只需重新下载，避免重复生成和扣费。

## 开发者接口参考

114 正式环境尚未开放。客户端调用示例见[开发者手册](../client/README.md)，运维要求见[验收与回退](114-员工API验收与回退.md)。网关为 `https://172.16.4.114`。旧环境文档已单独归档。

### 身份和传输

员工先在已授权设备的登录态页面 `/am/employee` 用新的六位 Google Authenticator 动态码申请。Mac 页面使用 `apply_mac`，在消费动态码前检查免安装包。网页自动请求 `GET /am/employee/mac`，仅允许登录本人在绑定设备、绑定 IP 上领取通用签名包。下载不包含凭据，不消耗授权，不延长窗口。本机辅助程序用同一员工证书在同一来源 IP 领取凭据，在 Mac 使用当前用户的本机专用钥匙串项保存，Windows 沿用 DPAPI，随后调用 `/am/api/me` 确认激活。初始化最多 2 小时（7200 秒）。期间可领取同一凭据，首次认证成功即清除领取密文。网关重启会丢失未领取凭据的解密能力，尚未领取时请重新验证。已在本地密封的凭据可在剩余窗口内用 `comfy-am status` 确认。已激活的凭据无需按窗口续签。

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
