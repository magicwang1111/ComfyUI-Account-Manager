# HTTP 连接监控第二阶段

## 基线与实施方案

开发基线：`1026ad1`，分支 `feature/http-connection-monitor`。保留已有未跟踪文件。
生产仅只读核查，本阶段不安装、不重启、不更改 Keep-Alive。

1. 增加独立 HTTP transport 追踪器，接入已有外层 middleware、response prepare 和请求任务完成回调。用弱引用识别真实 transport，UUID 区分复用的 FD；保持现有 WS 指标独立。先验证顺序复用、流式响应、FileResponse、断开和多账号。
2. 增加 2 秒轻量采样、分钟聚合、突增证据、路由/账号/空闲分布，扩展现有独立历史数据库及管理员页面。存储不访问调度数据库。
3. 提供只读 before/after/compare 工具，隔离环境验证 450 条独立静态资源连接与默认/120/60/30 秒超时；默认组真实等待超过 3630 秒，不用加速时钟冒充实测。
4. 补充浏览器与代理复用对照、性能/故障降级测试，整理部署、回滚与未验证项；按功能中文提交。

## 已检查的启动与身份路径

生产业务 Python 环境为 `/mnt/miniconda/envs/comfyui/bin/python`，aiohttp 3.13.5，前端 1.55.18。
独立后台 venv 的 aiohttp 版本不同，不能代替业务环境检查结果。
`server.py` → `AppRunner(self.app, access_log=None)` → `Application._make_handler` → `Server` → `RequestHandler`。
`Application(handler_args=...)` 的构造参数可以覆盖 runner 参数，但当前插件接入时 Application 已构造；不得私改 `_handler_args` 或全局替换类。
默认 RequestHandler 参数 3630 秒是源码事实；生产现有进程的有效值尚无观测接口，必须标为待验证。新增采集读取公开 `request.protocol.keepalive_timeout` 属性，以实际协议对象为证据。

Account Manager 的 JWT middleware 对 `/assets`、`/extensions`、`/scripts` 等前端资源同样执行认证；公开路径为登录/注册等及 `/account-manager*`。因此直接复用 `request['user_id']` / `request['user']`，不新增逐请求 JWT 或数据库查询；公开路径未认证时保持未知。

## 证据边界

HTTP 连接首次可见时间是首次请求时间，不是 TCP 握手时间。尚未发送请求及启动前未再次请求的 TCP，只能通过 OS 数据列为未分类。不能用 TCP−WS 算空闲 HTTP。
Handler 返回不等于响应完成。aiohttp 3.13.5 的 `_handle_request` 任务结果 `(StreamResponse, reset)` 在 `finish_response / write_eof` 后产生；只读适配此已验证版本，其他版本降级未知，不修改方法。应用写完不等于客户端已收到，也不等于文件句柄/TCP 已关闭。
关闭使用弱引用和 `transport.is_closing()` 周期观测，时间为采样上界；关闭原因未知，不推断为 keepalive。socket inode/FD/四元组关联为非原子采样，明确竞态限制。
一个 transport 可以观察到多个账号；单账号也只表示观察关联，不是唯一设备所有者。未知请求可与已认证请求共用连接；不得把该连接全部请求追溯归属某个账号。匿名浏览器 Cookie 只是客户端声明，页面归属没有可信证据时保持未知。
缩短 Keep-Alive 可降低已完成请求的空闲存量，不降低同一批并发请求的初始峰值。

## 实现与配置

新增 `utils/http_connection_monitor.py`，通过 transport 弱键及独立 UUID 识别连接，连接元数据不持有 request、response、protocol 或 transport 的强引用。WS 握手适配仅临时保存 response 弱引用。FD/四元组仅用于同一快照中的辅助关联，不能作为生命周期主键。Linux 生命周期使用 PID + `/proc/self/stat` start ticks；不支持 `/proc` 时用本进程监控会话 UUID。

新增 `utils/http_peaks.py`：默认每 2 秒在线程中数 FD，事件循环内读取已有连接元数据；不在请求路径执行 `/proc`、ss、SQL。详细 OS 分类仍由原采样周期完成。每分钟保存 FD 与观察连接数的 min/max/mean/last，轻量当前快照独立原子写入，不向历史库高频写入。采样峰值可能漏掉短于采样周期的瞬时峰值，FD 目录计数本身可能包括一个瞬时探测 FD。

|参数|默认|含义|
|---|---:|---|
|`AM_MONITOR_ENABLED`|0|第一阶段总开关，生产已启用|
|`AM_HTTP_MONITOR_ENABLED`|1|总监控启用后，是否附加 HTTP 追踪；0 保留第一阶段功能|
|`AM_HTTP_SAMPLE_SECONDS`|2|轻量周期，限制 1～5 秒|
|`AM_MONITOR_INTERVAL`|60|原详细分类/分钟持久化周期|
|`AM_MONITOR_MAX_RECORDS`|4096|原容量参数，同时限制 HTTP 活连接；请求元数据最多两倍|
|`AM_HTTP_SURGE_10S`|100|约 10 秒内首次观察到这么多 HTTP transport 时保存诊断；不是所有 OS TCP 的精确新增数|
|`AM_HTTP_FD_SURGE_60S`|300|最近最多 60 秒 FD 增长阈值|
|`AM_HTTP_ROUTE_SURGE_10S`|100|某路由类别首次涉及的连接突增阈值|
|`AM_HTTP_SINGLE_WARN`|300|大量只处理一次请求的存活连接提示|
|`AM_HTTP_EXHAUSTION_WARN_SECONDS`|600|使用率至少 70% 且线性估算在此时间耗尽时提示|
|`AM_HTTP_DIAGNOSTIC_COOLDOWN`|300|每种诊断事件冷却秒数|

新增配置只在进程启动时读取；无热修改业务行为。告警不暂停任务、封禁、断开、重启。
增长率须至少有 5 秒样本；耗尽时间只按短期净增长线性外推，可能因正常波动失真，显示“估算”。

账号关联上限：每连接 16 个不同认证账号、16 个客户端声明 browser ID；累计账号路由上限 256 个账号。超限设置 `identities_truncated` 或 `dropped/tracking_complete=false`，不影响请求。
所有用户 ID、用户名仅来自现有服务端认证结果。公开未认证资源保持未知，不加第二套鉴权。`unauthenticated_requests` 保留同连接上未知请求数量；后来登录不能追溯认证先前请求。

## 状态与统计口径

|状态|观测证据|
|---|---|
|`processing_http`|middleware 已进入，尚未准备响应头|
|`sending_http`|已准备普通响应头，请求任务尚未确认 write_eof 完成|
|`processing_media` / `sending_media`|媒体路由、媒体 Content-Type 或 Range 的活动请求|
|`sending_stream`|普通 StreamResponse 的活动生命周期，如 SSE；不要求持续收到数据|
|`upgrading`|WS 响应头准备阶段，尚未确认成功|
|`websocket`|独立观察到 WS writer 已建立|
|`response_written`|请求任务完成的瞬时状态；下一次 sweep 检查缓冲|
|`draining_http`|应用已完成响应，transport 写缓冲仍非空|
|`idle_http`|已确认响应完成、请求体已消费、响应允许复用、没有活动请求、写缓冲为空|
|`closing`|transport 已开始关闭，底层 socket FD 尚未消失|
|`closed`|弱引用消失或 socket FD 已失效；记录关闭事件后删除活动元数据|
|`unknown`|任务结束语义不支持或异常导致无法确认响应完成|
|OS `unclassified_tcp`|系统有入站 socket，但没有匹配到可观测 transport；可包含尚未发请求、监控前连接及采样竞态|

实际复现：405 响应可以先于大 POST 请求体消费完毕，aiohttp 随后仍会排空请求体。此时 `request_body_consumed=false`，不能因 write_eof 完成而标为空闲。监控不持有 payload，之后由协议排空完成的准确时刻无法确认，保持未知，直到下一次可确认请求或连接关闭。

活跃普通 HTTP、媒体/流式、空闲、WS、关闭中、未知互斥。OS `os_inbound_composition` 是另一组以实际系统 socket 为单位的非原子采样，和应用连接计数分开展示。请求总数不等于 TCP 数。
HTTP `total_response_bytes` 保持未知：sendfile、TLS 等情况下不能从应用对象准确得到总网络响应字节；`aiohttp_reported_output_bytes` 只是库的 writer 计数，不作 TCP 字节证据。TCP 最近收发时间沿用未知，不用请求时间冒充。

路由类别是固定集合；另提供 `/assets/*`、`/extensions/*`、`/scripts/*`、`/api/view` 等 `route_families` 维度。Range 是正交计数，不能和视频请求相加作为独立连接总数。动态文件名和查询参数不入库。同一连接可处理多个类别，各路由连接数不可相加。
路由累计请求数、首次涉及该类别的连接数以进程生命周期为范围。当前连接复用率：

- 复用连接占比 = 当前追踪连接中请求次数至少 2 的连接数 / 当前追踪连接数。
- 复用请求占比 = 当前连接上的（请求总数 − 连接数）/ 当前连接上的请求总数。
- 平均请求/连接 = 该类别累计请求数 / 曾处理该类别的不同连接数。

用户名排行按已观察认证身份关联端口；共享连接可出现在多个账号的关联明细，另提供共享/未知连接区域。账号过滤后的请求数只计该账号实际认证的请求；关联连接是曾观察到该账号的连接，不能将其所有请求都归给该账号。共享连接关联数会重叠，不强求相加等于 TCP 总数。活跃页面端口与连接端口分开，详见《用户连接端口统计口径》。

## 存储与兼容

继续使用 `resource-monitor/instance-PORT.json`、`history-PORT.sqlite3` 和原有轮转事件日志。分钟历史增加 `http_summary`、`peaks`；路由累计统计压缩存入同一 JSON 记录的 `http_routes_zlib`。历史趋势只返回轻量计数，路由仅解压每个进程生命周期的首尾样本：单条最多 4 MiB、整个查询最多 8 MiB，超额标记不完整，避免七天查询放大内存。无新数据库、无调度库写入。老记录没有字段时返回未知。
`http-light-PORT.json` 提供约 2 秒更新的轻量值，仅在生命周期匹配且 15 秒内新鲜时合并。完整路由/账号/连接明细仍按详细采样周期更新。后台默认每分钟刷新，可手动刷新。
`http-diagnostic-PORT-TIME.json` 为脱敏突增证据，最多 8 份/端口，并受现有容量/7天保留限制；小型 `http-incidents-PORT.json` 索引用于后台显示。事件/诊断目录沿用 0700、文件 0600。诊断里包含管理员所需的认证关联与端点，不宜直接对外分享；对外使用下述脱敏导出。
历史库仍有 64 MiB 硬容量上限。极端高基数下可能提前停止历史写入并记录降级；当前轻量/完整原子快照不依赖 SQL 成功。使用率监控与外部 `resource_observer.py resources` 可继续提供 OS 证据。容量和丢失计数必须一并查看，不能把不完整统计视为全量。

## 只读对照工具

```bash
python tools/http_connection_diagnostics.py record-before \
  --directory resource-monitor --ports 8180,8182,8183 \
  --minutes 60 --note '关闭测试页面前' --out before.json
python tools/http_connection_diagnostics.py record-after \
  --directory resource-monitor --ports 8180,8182,8183 \
  --minutes 60 --note '关闭测试页面后120秒' --out after.json
python tools/http_connection_diagnostics.py compare before.json after.json --out compare.json
```

`current` 同样输出 JSON/Markdown；`--user` 可按服务端认证账号 ID 或用户名过滤关联统计。实例总量/路由仍明确标为实例范围，不把它们冒充该账号的请求。导出不含端点、原始用户名、文件路径及 URL；账号 ID 转为确定性哈希伪名（不是不可逆匿名保证）。操作描述不得填写凭据或签名 URL。
比较发现进程改变、快照过期或字段缺失时返回未知，不把重启后的降低当作正常释放。关闭页面/重新打开前后应额外分别记录 30、120、300 秒样本。

## Keep-Alive 优化决策

本版本仅增加观测，不自动改变超时。当前核心没有对应 CLI 参数；`Application(handler_args=...)` 是构造时公开入口，但现有插件拿到的是已构造的 Application，没有公开的就地 setter。修改私有 `_handler_args`、替换全局 AppRunner、定时强关空闲连接都没有采用。
生产只读进程检查未发现 nginx/haproxy/caddy/apache2/traefik，但无法排除容器、上游转发器、客户端代理或网络设备。需要访问链路的独立证据，不能由响应尺寸匹配断言代理存在。
若上线监控确认空闲 HTTP 是主要存量且需要在该核心设置 60/120 秒，建议独立评审 `docs/patches/comfyui-http-keepalive.patch`：只向 AppRunner 传入明确参数，新增 `COMFYUI_HTTP_KEEPALIVE_SECONDS`，缺省仍为 3630。补丁已能在当前核心上 `git apply --check`；只在测试沙箱副本应用，不修改本地原核心或生产核心。
`tools/resource_sandbox.py --http-keepalive-seconds 60` 会复制 server.py 和默认工作流到独立目录，再应用该补丁并启动；不会写原核心。每次核心升级都应重新检查补丁适用性及有效协议值。
