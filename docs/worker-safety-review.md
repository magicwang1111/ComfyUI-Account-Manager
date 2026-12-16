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
- 开启归属后，关闭开关不能直接接管已有 epoch。回退前暂停领取、核对未决任务、保留兼容写入者，保留所有新增字段和账本。隔离跨注册保留，不通过重启、清除手动暂停或关闭开关解除。只有下述受控恢复流程可以自动解除与本次探针匹配的死亡隔离。未完成受控恢复演练前不要在生产启用隔离。
- 观测文件含进程身份、样本序号、阶段、最近成功心跳、失败计数、隔离原因及线程死亡观测时间。过期 15 秒、PID 或 Linux 进程启动时钟不符时归为未知。worker_epoch 在未启用注册校验时只用于观测。指标按模块和方法分类，最近 256 次提供等待、事务体、提交耗时的样本数、P95、P99 和最大值，单位毫秒。失败、回滚单列。事务体时间不含提交，指标不覆盖所有隐式事务。
- 轻量采样独立运行时使用 `python tools/resource_ops.py observe-workers --ports 8180,8181,8182,8183,8184,8185,8186,8187 --dry-run`。只读取本机进程与快照，输出本地报告。实际定时采样只保留一个写入观察状态的入口，避免与 watchdog 重复。未改变守护周期或接入外部通知。

## 执行线程自动恢复

仅处理进程与 HTTP 仍存活、已确认消费线程死亡且没有未决任务的端口。原 watchdog 继续负责进程退出。两个入口与人工维护共用同一个主机锁。单次只恢复一个端口，其他七个端口必须健康。系统没有自动重发外部任务、强杀进程或新建执行线程的路径。

### 上线顺序

1. 核对默认数据库路径、写入者版本和隔离备份。恢复定时器单独使用 AM_WORKER_RECOVERY_PYTHON，默认 /usr/bin/python3。安装脚本用自身进程和信号 0 验证 pidfd 能力，失败时不生成新服务。调整解释器后需重新生成服务单元并核对 ExecStart。日常维护、原 watchdog 和业务实例继续使用原解释器。确认 Linux 支持 pidfd，启动目录下的 main.py 与插件所属 ComfyUI 一致。检查监控目录、数据库、操作状态目录和启动脚本权限。确保管理脚本启动的新进程能继承对应插件开关。
2. 全部实例先开 AM_WORKER_OBSERVE=1。归属校验、隔离和探针依次使用 AM_WORKER_OWNERSHIP=1、AM_WORKER_ISOLATE=1、AM_WORKER_PROBE=1。生产启用隔离前先在隔离环境完整演练。只有观测开关时会报告未就绪，不会通过重启检查。探针是插件内固定的单节点图，不接收用户工作流，不写普通任务或用户历史。
3. tools/install_resource_ops.sh 生成 comfyui-worker-recovery.timer，首次安装不启用此定时器。经批准单独启动后，开机 300 秒后首次执行，每次结束后约 10 秒再次检查。使用与其他运维服务相同的环境文件。已有定时器升级时保持原启用状态。手工模拟单次检查可运行以下命令。

```sh
/usr/bin/python3 tools/resource_ops.py worker-recovery --ports 8180,8181,8182,8183,8184,8185,8186,8187 --dry-run
```

4. 保持 AM_WORKER_RECOVERY=0 模拟至少 24 小时，核对高峰和空闲期数据。模拟命令写本地报告、连续样本和监控状态，不修改调度数据库或重启预算。插件自身隔离开关独立生效。监控完整快照需在 30 秒内，默认 60 秒采样时可能等待下一轮。监控缺失、请求或传输状态不明、机器压力超限、数据库或表缺失、人工维护、任何排队或在途任务、未决外部调用、待发布历史与上传都会阻止重启。
5. 通过演练并取得生产策略批准后，在运维环境中填写单端口 AM_WORKER_RECOVERY_PORTS、独立审批人 AM_WORKER_RECOVERY_APPROVED_BY，最后设置 AM_WORKER_RECOVERY=1。每次执行均复核。日常维护审批不能替代恢复审批。程序不自行判断审批真实性或模拟时长。

### 处置和回退

- 两轮新鲜快照的 PID、进程启动时钟、epoch 必须一致，样本序号和时间都必须递增。启动不足 300 秒、HTTP 超时、长任务和无任务不会单独触发重启。
- 操作前持久化预算。每端口滚动一小时最多三次，间隔至少 300 秒、600 秒。只向核验过的 pidfd 发送 SIGTERM，等待最多 30 秒。确认退出、端口可绑定后仅调用管理脚本 start。验证期限从停止前起算 360 秒，单次系统调用可能延迟返回。
- 新 PID 和新 epoch 必须保留原死亡隔离。HTTP 可用、两次递增心跳后，向 scheduler_worker_probes 写入一次性请求。原队列消费线程领取并执行，完成回调核对随机值。再次检查实例、数据库、人工暂停和隔离归属后才允许放行。任何阶段失败都需检查隔离和现场，禁止清表、重放或直接重启绕过验证。
- 查看状态目录的 worker-recovery.json 和 worker-recovery.jsonl，以及实例卡片中的近期阶段和原因。常见阻断包括 peer_unhealthy、cloud_call、maintenance、registration_or_heartbeat、transfer_or_snapshot。恢复失败后如进程已退出或新进程仍隔离，转人工。关闭自动动作时将 AM_WORKER_RECOVERY 设为 0，停止该定时器，等待当前服务结束，保留数据库、预算、日志及人工维护标记。切勿在未核对任务归属时关闭归属校验。

### 空归档和 HTTP 诊断

- `no_artifacts` 在登记空任务时就可能出现。仅当产物数为零、私有清单已上传、完成时间已写入时通过该项检查。清单仍排队、上传中或状态未知时继续阻断。
- 启动检查会在原超时范围内等待登录页和任务接口可用。进入稳定观察后，任意探测失败仍停止后续滚动。不要将一次 HTTP 超时作为执行线程已死亡的证据。
- 开启 AM_WORKER_OBSERVE 后，实例每秒在 aiohttp 事件循环上更新一次时间戳，独立线程采样。巡检和每日维护在失败日志的 evidence 中记录匹配进程的快照年龄、心跳失败数和事件循环进度。`loop_age_ms` 是采样时距最近回调的毫秒数，`recent_loop_delay_ms` 是最近一分钟内最后一次明显延迟的额外毫秒数。缺少字段或样本过期时不能推断事件循环正常。对照请求超时、机器负载和磁盘压力分析，避免将采样时间误当成请求耗时。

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
- 自动恢复已经接入插件和独立定时器。生产启用前仍需在隔离主机验证真实管理脚本、进程退出与启动、新进程加载开关、监控采样和隔离解除的完整流程。
- 测试负责人补齐正常与双倍峰值对照、24 小时稳定性、回滚演练。保留分阶段灰度观察窗口。未凭本地短测调整超时、迁移数据库或开启生产自动动作。
