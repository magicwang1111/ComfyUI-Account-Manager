# 管理员监控实现约定

独立包 `monitor` 不导入仓库根插件及 `utils`。所有原始数据读取均为只读；仅 monitor.sqlite3 可写。时间为 UTC 秒，区间左闭右开，展示与日桶默认 Asia/Shanghai。未知值用 null。

## 文件职责与线程

- source.py / diagnostics.py / store.py / reports.py：源数据投影、受控诊断、任务同步、查询统计。
- collector.py / sampling.py：实例及主机采样、分钟/小时历史、占用估算。
- config.py / auth.py / api.py / __main__.py / locking.py：配置、独立认证、HTTP、进程生命周期。
- static/：原生本地 HTML/CSS/JS，无 CDN。
- HTTP 报表和密码工作放到有界线程池；采样和同步分别使用单独串行后台工作循环，避免首次回填阻塞实时。

## Python 接口

- `Source(path).snapshot()` → `{workers: [...], draining: [port,...] | null, jobs: [活动安全任务], counts: {queued,running,waiting,...}}`；读取失败抛异常。
- `Source(path).cloud_calls(prompt_id, owner_id)` → 安全调用线索列表；禁止读取请求/响应正文。
- `Store(path)` 初始化 monitor 库，`.connect()` 返回新连接；`.sync_status()` 返回同步元信息。
- `SyncEngine(source, store, batch_size=200).tick()` 执行有界增量/活动复核/历史批次，游标与数据原子提交。
- `Reports(store).jobs(params, accounts)` → `{items,total,next_cursor}`，`.job(prompt_id, accounts)` → 安全任务或 None，`.users(params, accounts)` → `{items,total}`，`.series(params, accounts)` → `{buckets,summary,...}`。params 为 HTTP 字符串参数，accounts 为 `{id:{username,admin}}`，无密码。非法参数抛 ValueError。
- `Collector(source, config).sample()` → `{at,last_success_at,host,instances,counts,active_jobs,alerts,partial}`；失败保留最后成功时间，实例未知。
- `ResourceHistory(path, interval=5, minute_days=30, hour_days=365).observe(snapshot)`；`.series(start,end,grain='hour',timezone='Asia/Shanghai',owner_id=None)` → `{buckets,instances,owner_seconds,coverage,...}`；`.flush()` / `.cleanup(now)`。跨重启不续算。
- config 使用属性：ports（整数列表），interval，heartbeat_timeout，disk_paths（Path 列表），queue_warn_seconds，running_warn_seconds，memory_warn_percent（可用百分比），disk_warn_gb，demo。

## HTTP

全部业务 API `/api` 前缀：POST login/logout，GET session/overview/jobs/jobs/{prompt_id}/users/series/export.csv。公开仅 /login 和 login.css/login.js；主界面 / 与 /static/app.* 必须鉴权。

所有 JSON 附 `generated_at, last_success_at, partial, sync`；认证错误 401/403，非法过滤 400，不可用 503，限流 429。

- session: `{user:{id,username}, demo, timezone, refresh_seconds}`。
- overview: Collector 快照，加 `sync`、`recent`（20 条终态任务数组）。host: cpu_percent, memory_total, memory_used, memory_available, memory_percent, swap_total, swap_used, swap_percent, disks（path,total,free,used,percent）。instances: port,pid,connection,work_state,draining,cpu_percent,rss_bytes,heartbeat_age,prompt_id,owner_id,observed_seconds,anomaly。counts 为共享库任务计数，instance_counts 为各实例状态数。
- jobs 参数：from/to, time_basis=submitted|finished, owner_id, status（逗号分隔，另支持 terminal/abnormal）, ingress_port, worker_port, prompt_id, reason_code, limit（默认50，最多200）, cursor。任务字段 prompt_id,owner_id,username,deleted_user,sequence,status,ingress_port,worker_port,submitted_at,started_at,finished_at,wait_round,queue_seconds,total_seconds,reason_code,summary,node_id,node_type,provider,error_code,suggestion,diagnostic_source,last_checked_at,source_missing。详情增加 cloud_calls 与 attribution_note。
- users 参数：from/to, search, sort, direction, page, limit。条目 owner_id,username,deleted_user,submitted,completed,failed,cancelled,worker_lost,queued,running,waiting,success_rate,queue_avg,queue_p95,duration_avg,duration_p95,occupancy_seconds,last_job,last_abnormal。
- series 参数 from/to, grain=hour|day, timezone, owner_id；buckets 每条 start,end,submitted,completed,failed,cancelled,worker_lost,active_users,queue_avg,queue_p95,duration_avg,duration_p95；summary 同口径汇总；API 增加 `resources` 为 ResourceHistory.series 返回值。
- export.csv：kind=jobs|users，复用过滤，超过10000行拒绝。UTF-8 BOM，公式防护，生成时间；全量响应前再次鉴权。

资源/实例趋势是全机口径，用户选择仅影响任务趋势与 owner_seconds。成功率 completed/(completed+failed+worker_lost)。用户结果按提交批次，吞吐按结束时间。P95 从有效原始样本取 ceil(.95*N)。正在 waiting 的任务不占实例；占用仅采样估计。

### 资源历史返回字段

`resources.buckets` 每项包含 `start,end,cpu_percent,memory_percent,memory_available,memory_used,swap_percent,disk_free,queued,running,waiting`；这些指标是按有效秒加权的均值，磁盘剩余为已配置且去重的卷合计。峰值字段为 `cpu_peak,memory_peak,memory_available_peak,memory_used_peak,swap_peak,disk_free_peak,queued_peak,running_peak,waiting_peak`。另含 `samples,coverage,owner_seconds,instances`，没有资源观测时指标为 null，覆盖率为零。

`resources.instances` 为全范围汇总，桶内 `instances` 为该桶汇总，每项 `port,coverage,online_rate,busy_rate,known_seconds,online_seconds,busy_seconds,unknown_seconds,samples,cpu_percent,rss_bytes`。三个比率为 0～1，CPU 和内存百分数为 0～100（实例 CPU 可超过 100）。

`resources.owners` 是 `{owner_id: 实例秒}` 映射；`resources.owner_seconds` 是选择用户的总占用（未筛选时为所有用户总占用），无可判断采样时为 null。`coverage_start,coverage_end` 返回实际资源覆盖，`precision_limited` 表示边界截断了无法精确切分的分钟/小时汇总，相关边界数据被省略。`effective_end` 排除未来时间，`occupancy_estimate=true`。

资源查询使用完整小时的原始加权分量作精确合并，边界、未汇总或失效的小时回到分钟查询；不平均已有均值，也不将整小时分摊进局部范围。写入任何分钟时，在同一事务中使该小时汇总失效，重算后再复用。此实现调整用于满足完整 30 天资源查询的性能目标，统计口径保持不变。在线但忙闲未知不视作已观察到零占用。分钟写入失败时缓冲上限 120 个分钟，超限舍弃最早分量作为采样缺口，并记录 `ResourceHistory.dropped_intervals`。
