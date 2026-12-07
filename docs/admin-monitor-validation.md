# 管理员监控实施与验收记录

日期：2026-12-07。分支：`feat/admin-monitor`。仅本地开发与合成数据验证，未连接或部署 172.16.4.220，未调用真实付费生成 API。

以上为最初本地验收阶段的范围。管理员随后另行授权合并 main 并部署到 220，实际部署及追加验证见 [220 部署记录](admin-monitor-deployment-220.md)。

## 已完成的功能与结构

独立 `python -m monitor` 进程提供 aiohttp 页面/API，默认 `127.0.0.1:8191`。调度源采用 SQLite URI `mode=ro` 与 `query_only`，账号 JSON 逐请求只读校验；任务索引与资源历史仅写 monitor.sqlite3。单独的串行同步循环和采样循环防止初次导入阻塞实时采集；报表及 bcrypt 在有界线程池执行。无 ComfyUI/Torch 导入，无前端开发服务器/CDN。

已实现独立管理员登录/退出、8 小时会话、实时服务器与八实例状态、最近 20 条任务、详情及受控诊断、全部用户与历史账号统计、小时/天任务及资源趋势、服务端分页与筛选、CSV、页面告警、历史分批回填/增量/周期校对、保留清理、重启续传、OS 进程锁。五个导航视图、13 组本地 SVG 趋势、详情保留、滚动阅读防跳行、权限失效清空及演示标识均已接通实际接口。

| 文件 | 职责 |
|---|---|
| monitor/__init__.py、__main__.py、config.py | 无插件副作用的入口、配置与生命周期 |
| monitor/auth.py、api.py、locking.py | 管理员验证、HTTP/CSV、同源边界与独立进程锁 |
| monitor/source.py、diagnostics.py | 只读窄字段投影、受控诊断、云端安全线索 |
| monitor/store.py、reports.py | 轻量任务索引、同步游标、筛选分页、统计与 P95 |
| monitor/collector.py、sampling.py | 主机/进程观察、分钟积分、小时分量、覆盖/占用及保留 |
| monitor/static/ 六个文件 | 登录与五视图 HTML/CSS/JS |
| monitor/requirements.txt | 独立轻量依赖 |
| tests/test_monitor_*.py 七个文件 | 数据、安全、统计、采样、独立复核和 Linux 实测 |
| tests/monitor_benchmark.py、monitor_resource_benchmark.py、monitor_http_benchmark.py | 10 万任务、30 天资源、真实 HTTP 基准 |
| tests/monitor_browser.py、tools/monitor_demo.py | 真实浏览器验收、独立合成环境及临时随机凭据 |
| docs/2026-12-07-admin-monitor-plan.md、admin-monitor-contract.md、admin-monitor.md、本文件 | 原确认方案、实现约定、运行部署和验收证据 |
| README.md、.gitignore | 监控文档入口与运行数据排除规则 |

未修改现有账号、调度、恢复、计费防重、云端插件、工作流或 ComfyUI 核心代码。

## 自动化测试

Windows 11 10.0.26300，Python 3.13.12，独立虚拟环境。

最终命令：

```text
python -m pytest --rootdir=tests --confcutdir=tests \
  tests/test_monitor_http.py tests/test_monitor_sync.py tests/test_monitor_reports.py \
  tests/test_monitor_sampling.py tests/test_monitor_security_review.py \
  tests/test_monitor_data_review.py tests/test_monitor_linux.py \
  tests/test_scheduler_store.py tests/test_users_db.py tests/test_history_store.py \
  tests/test_cloud_calls.py tests/test_cloud_poller.py tests/test_rolling_restart.py \
  tests/test_resource_observer.py tests/test_recovery_providers.py \
  -q --tb=short -o asyncio_default_fixture_loop_scope=function
```

结果：**183 passed，1 skipped，31 subtests passed，15.46 秒，无警告**。唯一跳过项为必须真实 Linux 内核的 CLI 测试，该项已在 WSL 实跑通过。这里的反斜杠仅表示命令分行，PowerShell 使用一行或反引号续行。

Ubuntu 24.04.4 LTS / WSL2，Linux 6.18.58.1，Python 3.12.3：同一提交内容的全部七个监控测试文件 **80 passed，19 subtests passed，8.38 秒**。真实 Linux 子进程测试验证身份、CPU 预热/RSS、CLI 启动、管理员登录、不同端口重复启动拒绝、停止不影响模拟实例、再次启动保留历史，源 SQLite 字节保持不变。

覆盖内容包括：

- 计划 6.6 固定样例：当日提交 5、活跃 2、结束成功 2/失败 1/取消 1/失联 1；提交批次成功率 1/3；排队均值 16.25 秒/P95 30；端到端均值 61.25 秒/P95 120。跨边界任务不重复计数。
- 连续 60 秒样例：可判定 50、在线 40、忙 20 → 覆盖 83.33%、在线率 80%、忙碌率 50%；用户占用 20 秒。跨整点的 5 秒占用正确拆为 2+3 秒。
- 无任务、改名、删除账号；多轮 waiting/恢复、跨端口、成功带 error、失联迟到成功、同秒分页、负值/非有限时间、诊断缺失与秘密过滤。
- 匿名、普通用户、页面/静态/API/详情/CSV 直连、伪造/过期会话、删除/降权/改密、委托令牌拒绝、并发登录限流、Cookie 名称、Host/Origin、SQL 注入、Unicode CSV 公式前缀。
- PID 退出/变化/重用/权限不足、CPU 首样本、排空、心跳超时、源缺失/真实锁定/恢复、历史导入中断及回放、替换来源、回滚时钟、跨重启缺口、小时清理幂等、时区边界、目标写失败与有界缓冲。
- 独立 SQLite authorizer 证明源读取不涉及 workflow payload、云端请求/响应；即便关闭 query_only，mode=ro 仍拒绝源写入；并发修改下报表使用同一个 WAL 读取快照。

`test_async_video.py` 依赖完整 ComfyUI `comfy` 模块，独立环境收集时报缺失；未将该文件描述为通过，也未为此加载模型或改动核心。本次没有改动其代码。调度、账号、历史、云端账本/轮询及恢复提供者等直接相关的纯 Python 回归已包含在上述 183 项内。

## 真实浏览器

Playwright Chromium，实际访问独立进程 `127.0.0.1:8191`，没有拦截/伪造 HTTP 响应。1512×1100 与 1366×768 验证，主页面无横向溢出，宽表在容器内滚动。

17 个步骤通过：管理员登录、主机总览、8 实例、最近 20 条记录、失败原因及节点、刷新保留详情、点击账号追溯、筛选该用户失败任务、下载同筛选 CSV、无任务用户、趋势、7/30 天切换、实例详情及历史比例、新结束任务出现、用户名 XSS 文本渲染、退出销毁会话、普通用户拒绝。

最终浏览器 Console 错误 **0**，HTTP 5xx **0**。登录点击至首页数据可用 **0.279 秒**；新增完成任务至页面自动可见 **2.463 秒**。文件/密钥测试标记不出现在页面与导出中。

以下合成截图保存在仓库外的 `screenshots/`，不含凭据，不纳入 Git：

- 01-login.png：登录页。
- 02-overview.png：首页与八实例。
- 03-recent.png：近期运行记录。
- 04-failure-detail.png：失败详情。
- 05-users.png：用户统计。
- 06-trends.png：使用趋势。
- 07-laptop.png：笔记本分辨率。

完整步骤与时延保存在同目录 browser-results.json。临时随机账号只存在本地独立 demo/users_db.json 与 login.txt，不修改正式账号。页面显示“合成演示数据”；任务/实例与历史曲线为合成数据，当前主机负载为开发机真实 psutil 读数。

## 性能测试

机器：Windows 11，32 个逻辑 CPU，约 63.8 GiB 内存。所有测量为本机结果，不能直接代表 220 的磁盘和负载。

源初始 **100,000** 条任务，每条 payload **8192 字节**；代表性源文件 **878,735,360 字节**。独立写入进程持续提交、领取并结束任务，最终 HTTP 测量索引含 **102,110** 条任务。没有为压测修改源生产索引。

| 初次导入与写入影响 | 实测 |
|---|---:|
| 分批冷导入 | 58.13 秒，501 个批次循环 |
| 导入进程 RSS 峰值 | 42.5 MiB |
| 导入期间平均 CPU | 单逻辑核 67.36%（不是全机 67%） |
| 导入中实时源快照 P95 / 最大 | 20.23 / 32.74 ms |
| 无监控源写入 P50 / P95 | 0.60 / 1.06 ms |
| 回填期间源写入 P50 / P95 | 1.74 / 3.10 ms |
| 稳态采集源写入 P50 / P95 | 1.81 / 3.92 ms |
| 三组源写入锁错误 | 均为 0 |
| 任务监控索引大小 | 51,982,336 字节，约 509 字节/任务 |

资源基准覆盖完整 **30 天**：43,200 主机分钟、345,600 实例分钟、345,600 用户分钟。小时聚合及重复清理分别约 1.52 / 2.01 秒；库约 93.23 MB，按该合成密度估算约 3.11 MB/天（SQLite 已分配空间可复用，不会因 DELETE 立即缩小文件）。资源单独查询最终 P95：7 天 107.95ms、30 天 379.50ms。

**最终真实 TCP HTTP 端到端结果**，每项预热后测 30 次；含登录会话校验、账号只读读取、后台 5 秒同步/采样、任务+资源查询、元数据、JSON 编解码，无内存响应缓存：

| 接口 | P50 ms | P95 ms |
|---|---:|---:|
| 首页 HTML | 1.00 | 1.59 |
| 总览 | 21.17 | 23.60 |
| 最近 20 条 | 21.18 | 22.30 |
| 24 小时任务首页 | 15.40 | 16.31 |
| 30 天用户统计（含占用） | 932.35 | 962.11 |
| 7 天趋势（含资源） | 248.04 | 270.62 |
| 30 天趋势（含资源） | 917.02 | 974.72 |

常用热查询 P95 均小于 1 秒。CSV 3,333 条、约 759 KB，3 次测量 P95 **137.99 ms**。10 万记录环境中，任务从结束到默认同步循环/API 可见 **5.061 秒**，小于两个 5 秒刷新周期；源同步/资源采样错误均为空。

第一轮 30 天 HTTP 用户/趋势 P95 为 1283/1264 ms，未达目标。已通过结束时间索引避免近期记录全表排序、上海时区 SQL 分桶、资源精确小时分量及跳过已覆盖的分钟区间优化，然后重测得到上表。小时分量保存加权和、有效秒、峰值、样本数，数值与分钟查询等价；未用平均值再平均，也未通过缓存掩盖查询成本。迟到分钟写入会在同事务使旧小时分量失效，边界与未聚合小时回退分钟。

EXPLAIN 验证：源状态计数走覆盖索引，增量走 INTEGER PRIMARY KEY，活动读取走 status/priority 索引；监控近期记录走 finished_at/ID，用户记录走 owner/time 索引。原始证据在外部 `benchmark/result.json`、`optimized-queries.json`、`http-result.json` 及 `resource-benchmark-hourly/`。

基准复现：

```text
python tests/monitor_benchmark.py --directory <新的外部基准目录> --rows 100000
python tests/monitor_resource_benchmark.py --directory <新的外部资源目录>
python tests/monitor_http_benchmark.py --benchmark <基准目录> --resources <资源目录>
```

## 独立审查与修复

由未编写对应模块的代理交叉复核，并由主代理集成验证。已修复且增加回归：

1. 多次 SELECT 跨状态修正混读 → 每个报表使用只读 WAL 事务快照。
2. HTTP 5xx 误推断云端生成失败 → 单列服务错误/生成结果待核实，保留安全状态码。
3. 非有限业务时间使 AVG 输出 Infinity → 时间规范化、无效样本计数与严格 JSON 测试。
4. Unicode 空白/格式字符前缀 CSV 公式 → 扩展前缀防护；用户导出使用与页面一致的占用排序。
5. 源/附属文件硬链接可绕过目标隔离与进程锁 → 路径和文件身份双重保护。
6. 异常 admin 标记被 truthy 解释 → 只接受 JSON 布尔值；旧 bcrypt 长密码仍按既有 72 字节规则验证。
7. 来源已替换但实时资源继续归属新任务 → 停止任务/实例归属，仅继续主机观察，要求重新建立索引。
8. 未知忙闲误显示用户占用零、回拨时钟重计、非整点时区归档分桶 → 独立有效时间与保守空缺处理。
9. 持续落盘失败导致缓冲无界 → 最多 120 分钟，超限丢弃作为缺口并提示，绝不补零。
10. 页面采集时间字段不一致、图表字号/表格宽度、favicon 未授权噪声 → 字段对齐与真实桌面浏览器复验。

所有明确可修问题已处理；没有保留已知权限绕过、源库写入或敏感诊断透传问题。仓库变更不包含账号、Cookie、SQLite、私有日志、生成截图或临时凭据。

## 已知边界与未验证范围

- 未部署 220；未实测该服务器的真实八实例、容器 PID 命名空间、TLS 证书/反向代理和生产权限。Linux 验证是 WSL 真内核/真进程，但 ComfyUI 实例与任务数据为合成。
- 未调用 Wan/Seedance/Gemini 付费 API。识别受控事件与既有表结构，未知节点/供应商不猜测；完整工作流与原始日志不在监控中提供。
- 历史来源只覆盖现有共享调度记录；入队前拒绝、已清理且未同步的任务、实际操作者、结果下载、监控前资源和完整多轮执行路径无法恢复。
- 旧终态任意修改依靠轮转校对，约为 `历史条数/批量 × 60 秒`；活动任务和失联任务另行优先复核。任务副本保留最新已知结论，不提供不可变事件审计。
- 资源忙碌/占用是采样估算。目标库长期不可写时缓冲有上限；失去的区间明确为空缺。非整点时区小时归档或自定义局部边界可能降级覆盖精度。
- 30 天综合查询已达标但接近 1 秒；更多账号、更多任务、更慢磁盘或并发管理员需在目标硬件重新测量。未宣称生产性能与本机一致。

生产安装、监听安全、SSH 隧道、systemd、日常停止、升级与回退见 [运行说明](admin-monitor.md)。本轮只准备文档，不执行生产操作。
