# 独立管理员监控运行说明

本服务统一只读观察本机共享调度库与 8180～8187 实例，提供服务器总览、最近 20 条结束任务、安全诊断、用户统计、趋势、分页历史与 CSV。仅 Account Manager 管理员可登录。它不是 ComfyUI 节点，不加载 ComfyUI、Torch、模型或现有插件初始化代码。停止监控不会停止 ComfyUI。

## 安装与启动

要求 Python 3.10+。下面所有源文件参数必须指向**已有**文件；监控不会创建或修复源库。监控库必须是独立文件。

Windows，在本仓库根目录的 PowerShell 执行：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r monitor\requirements.txt
.\.venv\Scripts\python.exe -m monitor --scheduler 'E:\AccountManagerData\scheduler.sqlite3' --users 'E:\AccountManagerData\users_db.json' --database 'E:\ComfyMonitorData\monitor.sqlite3'
```

Linux，在独立仓库副本根目录执行（路径为示例，部署时替换为实际路径）：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r monitor/requirements.txt
.venv/bin/python -m monitor \
  --scheduler /srv/account-manager/scheduler.sqlite3 \
  --users /srv/account-manager/users_db.json \
  --database /var/lib/comfy-monitor/monitor.sqlite3 \
  --disk-path /srv/comfy-output --host 127.0.0.1 --port 8191
```

访问 `http://127.0.0.1:8191`。使用现有 users_db.json 中带 admin 权限的用户名、原密码登录。没有默认管理员。普通用户、现有 JWT 和 Agent/任务委托令牌不能登录监控。会话默认绝对有效 8 小时，进程重启失效；删号、改密、降权在下一次请求生效；账号库暂不可读时拒绝访问。

前台按 Ctrl+C 停止。systemd 安装时用 `systemctl stop comfy-monitor`。升级和日常重启只操作监控进程；不要停止任何 ComfyUI 实例。

## 配置

`python -m monitor --help` 可查看全部参数。配置均为显式命令行参数，不导入现有插件 config.py。

| 参数 | 默认值 / 含义 |
|---|---|
| --scheduler / --users / --database | 必填：共享源库、账号文件、独立监控库 |
| --host / --port | 127.0.0.1 / 8191 |
| --ports | 8180,8181,8182,8183,8184,8185,8186,8187 |
| --interval | 5 秒；后台持续采集，页面未打开也采集 |
| --heartbeat-timeout | 60 秒，至少两倍采样周期；与实际调度器心跳/超时保持一致 |
| --disk-path | 可重复，默认监控库目录；同卷去重 |
| --queue-warn-seconds / --running-warn-seconds | 600 / 1800 秒，连续两次采样告警 |
| --memory-warn-percent / --disk-warn-gb | 可用内存低于 10% / 磁盘低于 15 GiB |
| --minute-days / --hour-days | 分钟明细保留 30 天 / 小时归档 365 天 |
| --batch-size | 每类同步批量 200；初次回填可配置 |
| --timezone | Asia/Shanghai（Windows 安装 tzdata） |
| --session-hours | 8 小时 |
| --public-origin | HTTPS 反向代理的精确外部来源，例如 https://monitor.example.internal |
| --tls-cert / --tls-key | 直接非回环监听时默认必需的 TLS 证书/私钥 |
| --allow-insecure-http | 显式允许内网 HTTP 直接访问；默认关闭，密码和会话不加密 |
| --demo | 明确标识合成演示数据；不自动生成或修改账号 |

监控目录只允许服务账号读写；账号文件只读且不得向普通用户开放。SQLite `mode=ro`、`query_only` 和短事务保护源库，兼容 WAL；不要使用 immutable 读取正在运行的源。Linux 需有读取源目录和现有 WAL/SHM 的权限，若 WAL 的共享内存文件尚未存在，SQLite 可能需要目录权限打开共享内存；请在部署前以服务账号做只读连通性检查，不能通过迁移/修复源库解决权限问题。

进程锁按规范化源路径（含硬链接身份）与目标库互斥，不随 HTTP 端口变化。Windows/Linux 使用 OS 文件锁，进程异常退出后自动释放。请使用同一服务账号运行；不要通过不同容器、不同临时目录规避共享锁。

## 数据与统计边界

- 共享队列只算一次；prompt_id 为唯一任务键。成功以 status=completed 为依据，error 字段非空不能证明失败。
- waiting 不占用实例；worker_port 可能被清空/覆盖，详情仅展示可核实的当前或最终执行端口，不能恢复未采集的执行段。
- 用户改名按稳定 ID 归属；已删除账号历史仍保留。只能确认归属账号，不能推断实际操作者、取消者或是否已下载结果。
- 提交量和用户结果按提交批次；结束吞吐按 finished_at。成功率为成功/(成功+失败+失联)，取消和未结束任务不进入分母。P95 从有效原始时长取 ceil(0.95×N)。
- 首次排队是 started_at-submitted_at；端到端耗时包含云端等待。占用仅按实际观测到的忙碌实例累计，为估算值。跨桶拆分，缺失、负耗时不参与平均。
- 覆盖率=可判定时间/范围已过秒数；在线率=在线/可判定秒；忙碌率=忙碌/在线且忙闲可判定秒。未知资源是空缺，不补零；启动前只能回填已有调度任务，不能回填 CPU 等真实历史。
- 每轮增量、活动任务复核及近期失联复核，历史反向批次回填；每分钟轮转校对旧行。旧终态被人工修改后的发现时间取决于完整校对周期，界面元数据提供上次完整校对时间。源已清理记录保留并标记。
- 来源文件替换、序号回退会暂停同步；管理员确认新来源后换一个新监控库路径重新导入。不要对源库做修复操作。
- 只输出受控诊断模板、安全节点编号与白名单类型/供应商。未知原因留空/未分类，不公开原始日志、提示词、请求或密钥。提交状态不明的云端调用，应先核对云端结果，避免重复付费。
- 报表范围左闭右开；自然日按配置时区。小时归档无法精确覆盖局部边界时舍弃该段并返回覆盖提示。用户筛选不改变全机资源曲线。
- CSV 最多 10000 行，超限缩小范围；UTF-8 BOM，公式注入防护，导出期间逐批复核权限。数据为生成时已知状态，不是不可变审计记录。

## 后续 220 部署步骤（本次未执行）

1. 在 172.16.4.220 准备独立仓库副本与 Python 虚拟环境，检出已验收的功能分支提交；不修改 D:\ComfyUI 或工作流，不安装到 8 个实例的启动钩子。
2. 核对生产实际共享 scheduler.sqlite3、users_db.json、输出磁盘路径及心跳阈值；为监控服务账号授予源文件只读权限和监控数据目录写权限。
3. 用前述 Linux 命令绑定 127.0.0.1:8191，检查日志、登录、8 个实例 PID/心跳身份、导入进度和监控库空间。
4. 优先使用 SSH 隧道：在管理员电脑执行 `ssh -L 8191:127.0.0.1:8191 运维账号@172.16.4.220`，本地访问 127.0.0.1:8191。
5. 多管理员访问时用专用主机名的 HTTPS 反向代理，后端仍绑定回环，传原始 Host，配置 `--public-origin https://monitor.example.internal`，限制内网来源。服务不信任任意 X-Forwarded-Host/Proto，不开放 CORS。
6. 直接 TLS 访问可配置 `--host 172.16.4.220 --tls-cert ... --tls-key ...`，访问 **https://172.16.4.220:8191**，证书须覆盖该 IP。
7. 如已明确选择内网明文访问，可配置 `--host 172.16.4.220 --port 8191 --allow-insecure-http`，访问 **http://172.16.4.220:8191/**。此选项保留管理员鉴权、Host/Origin 校验和会话过期，但不提供传输加密；仅在可信内网使用，不要暴露至公网。2026-12-07 按管理员要求采用此方式，具体见 [220 部署记录](admin-monitor-deployment-220.md)。
7. 验证数据后再启用下面的独立 systemd 单元。部署无需重启 ComfyUI。

Cookie 不按端口隔离。监控使用独立名称，避免覆盖 jwt_token，但浏览器仍可能把监控 Cookie 发给同主机其他端口；生产优先专用主机名或隧道。HTTPS 时 Cookie 自动设 Secure。

systemd 示例（把用户和路径替换为实际值）：

```ini
[Unit]
Description=ComfyUI read-only administrator monitor
After=network.target

[Service]
Type=simple
User=comfy-monitor
WorkingDirectory=/opt/comfy-account-manager
ExecStart=/opt/comfy-account-manager/.venv/bin/python -m monitor --scheduler /srv/account-manager/scheduler.sqlite3 --users /srv/account-manager/users_db.json --database /var/lib/comfy-monitor/monitor.sqlite3 --disk-path /srv/comfy-output
Restart=on-failure
RestartSec=5
UMask=0077
NoNewPrivileges=true
# 不配置独立 PrivateTmp；同一来源的互斥锁需使用约定共享临时目录。

[Install]
WantedBy=multi-user.target
```

## 升级、回退与故障排查

升级：停止监控 → 备份监控库（停止后复制，或用 SQLite backup）→ 记录当前 Git 提交 → 检出新提交并安装监控依赖 → 启动 → 验证登录/采集/导入状态。回退：仅停止监控，检出旧提交并恢复匹配版本的 monitor.sqlite3；源数据库无需回滚。未知新监控 schema 版本拒绝写入。

| 现象 | 处理 |
|---|---|
| 启动失败 | 检查端口占用、路径/权限、同来源重复进程、TLS 配置；不要删除运行中进程锁 |
| 调度采集失败 / 数据过期 | 检查源路径、WAL 可读性、短时锁或磁盘状态；程序自动重试，未知不等于离线 |
| 所有实例未知 | 核对进程可见权限、PID/命令行身份、端口配置及源表结构；跨容器 PID 命名空间不可直接归属 |
| 心跳超时 / 进程退出 | 先在运维侧核实实例；监控不自动重启、取消或补交任务 |
| 401/403 | 重新登录；核对管理员是否降权、改密或删除，不能使用插件 JWT |
| 503 accounts_unavailable | 修复账号文件的可读权限/完整 JSON；监控不写入账号库 |
| 429 | 等待 5 分钟登录限流窗口；不要反复重试 |
| 历史导入中 | 可继续查看实时状态；分批导入，关闭页面不影响进度，重启继续 |
| source_changed | 确认是否换库/序号回退；使用新监控库进行重扫，保留旧监控库备查 |
| 时区不可用 | `python -m pip install tzdata`，确认实际启动解释器 |
| 趋势空缺 | 该时段未采集或边界精度不足；空缺不是零使用 |
| 失败无明确原因 | 原始记录缺失、过长、不可可靠解析或类型不在白名单；凭任务 ID 在授权运维环境核对 |

## 可复现本地验收

```powershell
.\.venv\Scripts\python.exe -m pip install pytest pytest-asyncio playwright
.\.venv\Scripts\python.exe -m pytest --rootdir=tests --confcutdir=tests tests/test_monitor_http.py tests/test_monitor_sync.py tests/test_monitor_reports.py tests/test_monitor_sampling.py tests/test_monitor_security_review.py -q -o asyncio_default_fixture_loop_scope=function
.\.venv\Scripts\python.exe -m playwright install chromium
.\.venv\Scripts\python.exe tools/monitor_demo.py --directory 'C:\Temp\comfy-monitor-demo'
.\.venv\Scripts\python.exe tools/monitor_demo.py --directory 'C:\Temp\comfy-monitor-demo' --workers
```

最后一条在另一窗口维持合成心跳进程，再按启动命令指定该目录内三个文件并加 `--demo`。临时登录凭据在该目录 login.txt；不要提交这些文件。然后运行：

```powershell
.\.venv\Scripts\python.exe tests/monitor_browser.py --directory 'C:\Temp\comfy-monitor-demo' --output 'C:\Temp\comfy-monitor-screenshots'
```

测试根限制用于防止 pytest 导入仓库根的 ComfyUI 插件入口。所有测试仅使用合成数据；截图、凭据、SQLite、私有日志放仓库外。性能工具及本次实测结果见 [验收记录](admin-monitor-validation.md)。
