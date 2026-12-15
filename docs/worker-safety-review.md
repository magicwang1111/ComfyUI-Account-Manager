# 执行线程失联治理 · 插件分支验收记录

本分支基于 Account Manager `e60841a`。开发机 ComfyUI HEAD 为 `8f04fd6ec`，本地执行器原有的未提交改动包含等待事件。未改本体，未核验线上文件，未部署。**禁止据本报告直接放量或自动重启。**

## 实施边界

1. 插件在队列 get 入口保存实际消费线程引用，独立采样存活状态。首次 get 前仅能报告未观测。快照证明线程是否存活，无法单独判断长轮询或卡顿。
2. 领取生成 claim_id，插件在本地按 item_id 保存，不改队列元组。挂起和完成需匹配活动任务、端口、领取及注册身份。已知失联回调直接结束。未知挂起、暂存或发布错误使本地停止领取。通知与持久化在队列互斥锁外运行。
3. 新增 scheduler_workers.worker_epoch、registered_at、claim_id、quarantine_reason、quarantine_epoch 及 scheduler_jobs.worker_epoch、claim_id。字段可空。新增 scheduler_late_results 只记录迟到结果索引。history 库的 pending_history 暂存含业务数据的私有结果，不返回普通历史查询。缺失暂存时阻断本轮成功。调度状态已提交后发生发布失败时，仍可能显示 completed，暂存与检查点保留，需人工核对。禁止直接重跑。
4. 受管视频调用仅允许 staged 进入准备，同一租约仅允许一次 preparing 到 posting。进入准备与发送前，在账本事务内复核当前领取。已有结果核对租户。Agent 仅激活与 waiting 父任务和领取相符的 staged 记录。未覆盖的同步节点、外部代理和 SDK 的重试行为仍待逐项验证。
5. 仍保留原失联阈值和心跳周期。将回收时的日志定位移出写事务，事务内重新检查心跳。日志定位是候选采样值，文件轮转或新增候选可能缺少范围。仍由各进程扫描失联，未切换单扫描者。

## 开关与兼容

| 开关 | 默认 | 作用 |
|---|---|---|
| AM_WORKER_OBSERVE | 关闭 | 插件每 5 秒原子写入 AM_MONITOR_DIR 下的 worker-端口.json。守护进程同名开关控制附加观测 |
| AM_SQLITE_METRICS | 关闭 | 对已接入的显式 BEGIN IMMEDIATE 事务采样。通过线程快照输出 |
| AM_WORKER_OWNERSHIP | 关闭 | 启动时绑定进程 epoch。即使未开启，插件队列仍校验领取标识及 PID |
| AM_WORKER_ISOLATE | 关闭 | 仅在启用进程归属时生效。确认线程死亡、身份冲突或回调阻断后隔离，数据库可写后持久化。观察开关独立 |

- 先在隔离环境恢复一致性备份。全部写入者升级并排空旧活动任务后才能开启进程归属。旧 SQL 不认识新字段，混跑期没有可靠的写入隔离。旧版 Agent 可能忽略领取限制，避免新旧协调器同时处理同一批任务。
- 开启归属后，关闭开关不能直接接管已有 epoch。回退前暂停领取、核对未决任务、保留兼容写入者，保留所有新增字段和账本。隔离跨注册保留，不通过重启、清除手动暂停或关闭开关解除。当前无自动解除流程。未完成受控恢复演练前不要在生产启用隔离。
- 观测文件含进程身份、样本序号、阶段、最近成功心跳、失败计数、隔离原因及线程死亡观测时间。过期 15 秒、PID 或 Linux 进程启动时钟不符时归为未知。worker_epoch 在未启用注册校验时只用于观测。指标按模块和方法分类，最近 256 次提供等待、事务体、提交耗时的样本数、P95、P99 和最大值，单位毫秒。失败、回滚单列。事务体时间不含提交，指标不覆盖所有隐式事务。
- 轻量采样独立运行时使用 `python tools/resource_ops.py observe-workers --ports 8180,8181,8182,8183,8184,8185,8186,8187 --dry-run`。只读取本机进程与快照，输出本地报告。实际定时采样只保留一个写入观察状态的入口，避免与 watchdog 重复。未改变守护周期或接入外部通知。

## 复核步骤

在插件目录和 ComfyUI Python 环境执行。真实库仅在已授权环境按需只读检查。复现和负载测试一律在隔离目录执行。

```text
python tools/worker_safety_review.py --comfy-root ../..
python tools/reproduce_worker_loss.py --instances 8 --delay 65 --hold 15 --stage suspend --seed 42
python tools/reproduce_worker_loss.py --stage complete
python tools/reproduce_worker_loss.py --stage heartbeat
python tools/validate_port_upload.py --release-preflight --out <隔离目录>/checks.json
python -m unittest tests.test_resource_operations tests.test_history_store tests.test_sqlite_metrics tests.test_worker_safety_review tests.test_api_recovery tests.test_recovery_providers
python tools/load_test.py run --workers 8 --only light,agent,faults --out <隔离目录>/summary.json
```

- review 输出文件摘要和静态标记，不能验证运行时补丁顺序。可同时传入 --scheduler、--history、--agents 三个数据库路径，只输出汇总计数，非零或无法读取需人工检查。检查结果不能授权重启。
- 测试使用本地模拟服务商。预检前设环境变量 AM_LOSS_ROUNDS=100、AM_SQLITE_METRICS=1，清除 ACCOUNT_MANAGER_REAL_VIDEO 和 ACCOUNT_MANAGER_REAL_CALL。正式上线还需单独核对实际服务商、系统服务、定时器、手工运维入口和有效端口清单。
- 故障后保留 worker 快照与本地运维事件。按租户、任务及领取关联 scheduler_late_results 和 pending_history。结合 scheduler_cloud_calls、Agent 状态、检查点及服务商编号核对。已有编号只查询，结果未知冻结。不要输出完整历史、任务正文或凭据。禁止以删除暂存、清表或重放工作流代替核对。

## 本地验证结果

开发机 Windows，使用独立临时库和合成输入。仓库预检运行在 `9bd6af6`，其后只调整负载工具和本文。统计按实际测试入口列出，避免将重复执行算入总数。

| 检查 | 结果 |
|---|---|
| 30 组离线预检 | 29 组 unittest 共运行 372 项，其中 1 项跳过。监控 pytest 通过 128 项和 19 个子测试，跳过 1 项。两个跳过项分别依赖 Linux /proc 和 Linux 内核 |
| T01 插件队列 | Agent 与 Wan 各 100 次先失联再挂起，200 次随后领取和完成探针成功。Agent 未激活过期子任务，Wan 创建共 100 次。每个合成任务测试预留 1 MiB，保留磁盘预算检查。使用实际执行器和插件回调，未启动完整 HTTP 服务 |
| 可控时钟 | 3 种回调 × 15、60、65 秒逻辑延迟均符合断言。修复前失联后挂起抛普通 ValueError，完成可覆盖失联结果，旧心跳可覆盖新 PID。修复后拒绝以上操作 |
| 真实 SQLite 写锁 | 15、65、130 秒各一次，逻辑心跳年龄固定为 65 秒。15 秒组一次成功，后两组首次等待约 16.4 秒后超时，释放后复核成功。三组都保留 worker_lost。样本不足以估计长期分位数 |
| 八进程短测 | 新负载工具启用进程与领取校验，普通场景 9/9、Agent 混合 6/6、测试进程退出并注入锁竞争 8/8、模拟磁盘不足后恢复 3/3。模拟服务商接到 25 次创建，对应 25 条账本记录，每个调用最多 1 次。磁盘不足期间创建 0 次。最终 pending_history 为 0 |
| 领取耗时 | 新工具开启事务指标时，轻量和 Agent 场景 P95 分别 150、40 毫秒，另一次关闭指标为 20、20 毫秒。锁注入窗口为 1750 毫秒。各场景仅一次，数据不足以推断开销来源或达成性能门槛 |

负载工具直接驱动执行器及调度接口，使用 2 秒心跳和 8 秒失联阈值。退出故障由测试工具终止及重新启动自己创建的子进程。该场景不能证明线上守护可自动恢复。调度存储复现脚本中的 callback_returned 表示直接调用是否正常返回，专用冲突由插件队列处理，脚本以 passed 和进程退出码判断。

## 仍需阻断发布的项目

- 运维在放量前确认真实加载路径、核心等待协议、单消费者、唯一守护、备份恢复和维护标记。完成 Linux 环境回归、后台浏览器验收、通知渠道与外部发现 30 秒预算验证。
- 后端与业务负责人核对未受管付费出口、取消乱序、服务商幂等与隐式重试。待发布记录目前供人工核对，跨库补投和旧版本混跑回滚仍需专项验证。
- 自动恢复尚未实现。需要一个绑定新 epoch 的定向无付费探针、两次心跳、分阶段恢复状态和只解除本次隔离的流程。现有守护仅记录存活线程故障并阻止已隔离端口自动拉起。未知状态转人工，不自动强杀或补建执行线程。
- 测试负责人补齐正常与双倍峰值对照、24 小时稳定性、回滚演练。保留分阶段灰度观察窗口。未凭本地短测调整超时、迁移数据库或开启生产自动动作。
