# ComfyUI 全量兼容性与防回归系统 · 114 发布验收

当前实现覆盖提交级源码清点、已采集的运行契约对比、固定旧测试重放和 114 发布入口拦截。独立审查分支已初始化，正式基线和运行快照待核验。没有这些材料时 `release-check` 必须失败。仅使用脱敏材料和无付费测试。

## 清点范围和结论

本次按本地 Git 可达历史、北京时间统计至 `bae9884`。下表的时间点只作源码参照，无法据此推定服务器部署、插件版本或故障起因。

|日期|参照|提交|变更过 tests/ 的提交|当天涉及路径|静态路由|业务 TABLE|测试文件 / test_ 函数|
|---|---|---:|---:|---:|---:|---:|---:|
|12 月 28 日|`bf1a78b`|57|32|86|83|未找到|79 / 863|
|12 月 29 日|`82682d0`|186|146|257|115|150|128 / 1096|
|12 月 30 日|`bae9884`|25|17|68|115|150|131 / 1121|

统计包含 220 等同仓变更。AST 按文件、方法、路径表达式去重，可能遗漏动态注册和中间件，也会把文件迁移报为变化。TABLE 只是业务清单。未找到表不能推断没有节点。测试函数数不含参数展开，不能作为业务覆盖率。28 到 29 日两份 requirements 清单都有变化，cryptography 下限提升并增加 fido2。29 到 30 日静态对比未告警，但同一套行为测试能观察下列变化。

|修复|在父提交观察到的失败|修复提交|
|---|---|---|
|`f65b1e2`|保留插件链接时缺原生 video 描述|通过|
|`21a4c56`|Wan 成片在随机 video_ 子目录|通过|
|`4ccdeb4`|旧 URL 的 Range 请求为 404，预期 206 且字节匹配|通过|
|`85860a1`|提交丢失 front 字段|通过|
|`3f998e2`|普通插件输入触发 ProtectedInput|通过|
|`bae9884`|错误归属未抛出预期异常|通过|

`incidents` 对每一对使用 `c045462` 中的同一份测试，检查失败用例、错误特征、pytest 退出码和修复结果。`113e18d` 的 ACL 命令计划和 `522240d` 的历史索引恢复已加入 Linux 套件，父提交缺函数或模块，未计入上述六组。ACL 用临时文件并截获 setfacl，未改变系统 ACL。`ad8ba43` 复用 native_media 的目录和归属测试。`d883419` 的实现和测试已被 `b136031` 撤销，不冻结被撤回的网关改写。队列、已生成资产、真实历史回填、前端刷新、监控展示和实际 ACL 仍需外部验收。

## 在提交上运行

使用 Python 3.12、完整 Git 历史。保留 `c045462d9276d6495e419927d49bd2101afac4ee` 及其祖先，压缩合并前应将测试提交单独保存在受保护引用中。不要把未提交的工作目录当成候选构建。输出 `--out` 只新建，不覆盖旧报告。

```sh
python -m pip install -r monitor/requirements.txt pytest pytest-asyncio pillow httpx requests av numpy pyjwt bleach
python scripts/compatibility.py inventory --ref bae9884 --since 2026-12-28T00:00:00+08:00 --out test-results/changes.json
python scripts/compatibility.py baseline --ref 82682d0 --out test-results/source.json
python scripts/compatibility.py compare --ref 82682d0 --candidate bae9884
python scripts/compatibility.py regression --offline --suite quick
python -m pytest --rootdir=tests --confcutdir=tests -q tests/test_compatibility_114.py
```

`compare` 默认比较 main 与 HEAD，`runtime=false` 表示仅静态检查。`regression` 将候选 Python 文件与独立测试提交的 tests/ 导出到临时目录。需要另一个测试提交时可显式指定 `--oracle`，正式门禁仅接受独立审批指定的完整提交号。用例包含合成工作流、模拟供应商传输、原始回执重放、调度与真实本机 WebSocket 测试。三次独立调用测试只验证调用身份、发送次数和返回值，财务账本另验。

Linux 使用普通用户、util-linux 的 unshare 和 iproute2。每次测试仅启动回环接口，移除继承的业务环境变量，阻止 Python 外连及子进程。Windows 快速套件只有 Python 层拦截，不可代替隔离环境。只在隔离的无凭据主机运行可信测试。运行 `full` 时从指定的 ComfyUI 目录复制 folder_paths.py，跳过、缺依赖或缺测试均返回非零。`full` 为本项目选定集合，不含全仓手工脚本。真实工作流可先用 `python tools/workflow_inventory.py DIRECTORY` 在授权目录生成聚合统计，现有 browser_business_canvas.py 支持 `AM_WORKFLOW_INVENTORY`。不得将员工原始记录纳入 Git。

```sh
export AM114_COMFY_ROOT=/path/to/ComfyUI
python scripts/compatibility.py regression --offline --suite full --ref bae9884
python scripts/compatibility.py incidents --out test-results/replay.json
python scripts/compatibility.py release-check --out test-results/release.json
```

## 运行契约与独立审查

在隔离实例使用同一组脱敏输入，准备本地 JSON。顶层 `ref` 为完整提交，`versions` 需包含 ComfyUI、插件、依赖版本及 `folder_paths_sha256`，`object_info` 为原生完整响应，`http` 以脚本 `HTTP` 中的方法和路径为键。每个探针需给出 `status`、非空的 `request` 与 `response`，记录经过断言的请求、响应结构和关键值。用固定别名替代随机 ID、端口和时间。不要把令牌、员工文件名或正文写进探针。离线导入不访问服务器，输入真实性由采集和审查人员核实。节点端口、默认值、枚举、输出和 HTTP 探针保存摘要，顺序变化也会报告。保护原始快照，低熵字段摘要不能代替脱敏。

```sh
python scripts/compatibility.py baseline --ref "$STABLE" --observations stable-local.json --out baseline.json
python scripts/compatibility.py baseline --ref "$REV" --observations trial-local.json --out "$REV.json"
python scripts/compatibility.py compare --ref "$STABLE" --baseline baseline.json --candidate "$REV" --observations trial-local.json
```

独立审查分支 `origin/compatibility-114` 应限制写入，使用最新已核验的远程跟踪引用。门禁只读本地引用并锁定一次提交。需要四类材料。

- `baseline.json` 为核对实际部署后的稳定快照。`snapshots/<REV>.json` 为候选快照。
- `evidence/<摘要>.json` 为每个 `REQUIRED` 项目的独立验收记录，含 `ref`、`check`、`target`、`passed`、结构化 `results` 和 `paid_calls`。需有可核对的原始验收依据，外部记录由审查方负责。摘要按 `scripts.compatibility.digest` 对 JSON 对象计算，使用 Python `json.dumps(value, sort_keys=True, allow_nan=False)` 的默认空格及转义后计算 SHA-256。
- `approvals/<REV>.json` 包含 `baseline` 和 `candidate` 两个快照摘要、`oracle` 固定测试提交、`reviewer`、`rollback`、`paid_calls` 为 0、`checks` 从检查名到证据摘要的映射及 `approved_changes` 从精确差异文本到理由和影响的映射。无豁免填空对象。版本变化另填 `dependency_reason`。不能以豁免跳过测试失败。
- 发布时另存实际导出文件清单、依赖、试运行记录和回退点。运行报告只证明已查材料与测试结果，不验证外部记录的业务真实性。

## 实例核对、试运行与发布

正式池的版本以运行中进程可见的 `/pool`、启动入口和共享组件指纹为准。systemd 的 `RootDirectory` 和 `/pool` 挂载可以分属不同路径，目录名不足以确定部署版本。只读采集不导出任务、凭据或服务启动参数。原始清单留在受控环境。示例中的 SSH 别名必须预先核对。

```sh
ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes -o ClearAllForwardings=yes "$HOST" 'sudo -n /usr/bin/python3 -I -B -' < deploy/runtime_114.py > private-inventory.json
python -I scripts/compatibility.py inspect-deployment --ref "$REV" --observations private-inventory.json --out inspection.json
```

`files` 比较原始字节，`source_differences` 统一 CRLF 后再比较，`changed_since_start` 标记启动后有变化的文件。任一项异常都需要核实。无法从当前磁盘推断内存中的旧模块。`expected_worker` 是按提交算出的目标文件清单，只有实际匹配才能用于版本核对。`shared` 覆盖核心源码、插件、Python、依赖元数据、各供应商目录代码、调度器、数据库结构、网关与前端指纹。该摘要需要在独立验收时另行核实。它不能辨认所有动态加载、外部服务版本或已运行进程内存状态。

### 分开运行冻结和候选测试

```sh
python -I scripts/compatibility.py regression --offline --suite frozen --comfy "$AM114_COMFY_ROOT"
python -I scripts/compatibility.py regression --offline --suite candidate --oracle "$STABLE"
```

`frozen` 与原 `full` 同义。`candidate` 只在 Linux 断网环境运行，使用当前提交测试，额外导出 `--oracle` 的旧业务模块。四种创建和恢复组合使用真实 SQLite、调度器、检查点和回执文件，以模拟供应商传输验证三次合法调用。临时目录演练逐台修改和恢复 unit 文件，替代了 systemd、进程和真实 PNG 探针。测试独立于正式混合版本验收。归档测试在临时目录中允许限定的本机 Git 命令。`compatibility/separate-tests.json` 逐项登记另行运行的测试，包括其他环境、付费及人工测试。CI 检查遗漏、失效或重复分类。主干 PR 的独立候选任务与目标分支旧测试并行运行。

### 采集证据

`collect-runtime` 只连接隔离池第一个编辑器和调度器的固定 Unix 套接字。用测试网关身份，在带有该提交源码和 Git 历史的隔离 Linux 环境运行。仅提交合成的 EmptyImage 和 PreviewImage。自动验证节点、队列、WebSocket 状态、上传、读取、局部执行、历史、跨工作区拒绝。先提供独立网关观测 JSON，包含 `target` 为 `isolated`、`ref`、`versions`，以及 `http` 中的 `POST /am/api/prompt` 与 `POST /upload/mask`。命令直接输出摘要快照。发生提交超时先查试验队列，不自动重试。

```sh
python -I scripts/compatibility.py collect-runtime --target isolated --ref "$REV" --gateway trial-gateway.json --out "$REV.json"
python -I scripts/compatibility.py collect-evidence --stable "$STABLE" --ref "$REV" --source measurements --dest evidence --out checks.json
```

`versions` 必须包含经核实的 `worker` 文件清单、单一 `bootstrap` 摘要、`shared` 摘要和 `folder_paths_sha256`。不允许把候选清单当作旧部署证明。审查人还需记录依赖版本、部署差异和已知问题。`rollback` 必须等于稳定快照的完整提交号。

`collect-evidence` 汇总 `measurements/<检查名>.json`，只接受 `check`、`ref`、`target`、`paid_calls`、`results` 五个字段，要求隔离目标和整数零付费。逐项校验后生成内容寻址的证据文件与 `checks` 映射，不生成审批。字段、类型、等值与计数规则见 `scripts/evidence_114.py`。十五项包括原十四项和 `mixed_version_resume`，要求四组独立任务，逐组验证检查点、回执、数据库、画布、换机、释放、查询、单次受理与交付、零重复扣款。离线测试不能代替这些记录。浏览器、财务台账、ACL、真实隔离服务与其他原始测量仍需相应的外部验收程序和独立审查。

### 正式入口

`deploy/stage_114_pool.py` 已关闭 `activate` 和 `update`，旧安装器和更新器拒绝直接应用。`stage-native` 只暂存。`status`、`trial`、`stop-trial`、`preflight` 和 `check-update` 保留原有专项用途。共享网关、调度器、供应商与前端升级需分别规划，当前正式入口只切换 Worker。

```sh
git fetch origin main compatibility-114
python -I deploy/stage_114_pool.py "$HOST" rolling-update --rev main --comfy "$AM114_COMFY_ROOT"
```

只在正式授权后执行。入口要求 HEAD、本地 main、远端 main 和审查引用均已同步，门禁、旧版与候选冻结回归、候选套件通过后才会打包并传输。服务器端同时获取两把维护锁，核验已审查的共享组件和八台原进程版本。只更改已停派实例的 `/pool` 只读映射，保存原 unit 和清单到 `/var/backups/am114-workers-*`，启动后核对 PNG 结果、释放、心跳、PID 和实际文件。繁忙实例跳过并将批次标为不完整。复跑时核验已切换的版本。失败时仅在安全空闲条件下恢复原 unit 并复验，未能恢复或状态不明时保持停派，全部失败情况停止后续实例。禁止回滚共享数据库、重发订单或直接替换共享文件。

分支保护、独立审批权限、灰度观察和稳定版本晋升仍须另外落实。没有经过独立验证的 `baseline.json` 时，门禁必须报告 `RELEASE BLOCKED`。
