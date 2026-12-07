# 220 管理员监控部署记录

日期：2026-12-07。管理员在本地开发验收后明确要求合并 main 并部署，随后指定使用内网 HTTP 地址直接访问。该授权更新了原方案的“本次不部署”和默认隧道访问范围。

## 访问与版本

- 地址：**http://172.16.4.220:8191/**，使用原 Account Manager 管理员账号和密码。
- 显示真实调度与主机数据，没有开启 `--demo`，没有创建或修改正式账号。
- 功能合并提交：`c219692958f4e04db58c113dad9c7d85e469aab8`。
- 部署代码提交：`acbb149`（main）。其后部署记录提交仅修改文档。
- 代码目录：`/mnt/Comfyui-admin/monitor/releases/acbb149`。
- 独立 Python：`/mnt/Comfyui-admin/monitor/venv/bin/python`（Python 3.11）。
- 独立监控数据库：`/var/lib/comfy-monitor/monitor.sqlite3`。
- systemd 服务：`comfy-monitor.service`，已启用开机启动。

HTTP 不提供传输加密。此次按管理员要求使用 `--host 172.16.4.220 --port 8191 --allow-insecure-http`，保持管理员鉴权、Cookie 独立命名、Host/Origin 校验、会话失效和登录限流。需要加密时可按使用文档改用 TLS 或 HTTPS 代理。未修改防火墙或开放公网转发。

## 与 ComfyUI 隔离

源目录是 `/mnt/ComfyUI/custom_nodes/ComfyUI-Account-Manager`，只读访问其 `scheduler.sqlite3` 与 `users_db.json`。该既有插件工作区有本地修改，本次没有在其中执行 pull、reset 或部署覆盖。没有重启八个 ComfyUI 实例；部署前后 PID、端口和命令行身份一致。

监控以独立 systemd 服务运行。源文件现有权限为 root 私有，因此服务暂用 root 读取，未放宽源文件权限。服务配置 `ProtectSystem=strict`、`ReadOnlyPaths=<源目录>`、`NoNewPrivileges=true`，仅 `/var/lib/comfy-monitor` 和 `/tmp` 可写；额外隔离设备和内核参数。进程内源连接仍使用 `mode=ro`、`query_only`。没有对生产源数据库执行迁移、修复、清理或 checkpoint。

服务使用 `CPUQuota=50%`（半个逻辑核心）、`MemoryHigh=256M`、`MemoryMax=512M`、低 CPU/I/O 权重；实时采样 5 秒、历史同步每批 50 条。生产未运行压力测试或付费生成请求。

部署发现生产 SQLite 短连接退出会暂时移除 WAL/SHM，此时只读文件系统上的新连接不能创建侧文件。修复为在同步线程持有一个空闲只读连接，初次 SELECT 完全结束后不保留事务，防止最后连接关闭的侧文件删除窗口。Windows 和 Linux 合成库验证正常写入与 TRUNCATE checkpoint 均不被阻塞。连接无法建立时继续报告不可用并重试，不启用 `immutable`，不把未知数据当零。

## 实测记录

- 历史回填完成，核验时索引约 16,636 条；各状态数量与源库一致，之后继续增量同步。
- 八实例在线，现有 PID 均未变化。在线任务持续运行，未执行生产任务提交。
- 真实 Chromium 打开上述 IP 地址，重定向登录页成功；匿名 API、任务详情、CSV 和受保护脚本均返回 401，页面无 JavaScript 错误。
- 未持有正式管理员密码，因此未冒用账号执行生产登录；完整登录后交互在独立合成环境验证。
- 本次改动后的 Windows 监控测试：82 passed、1 Linux skip、19 subtests；真实 WSL Linux 定向回归：37 passed、11 subtests。
- 合成数据真实浏览器 18 项通过，包括 HTTP 复制回退、账号登录、首页、八实例、近期记录、失败诊断、用户筛选、趋势、CSV、自动刷新、退出和普通用户拒绝；Console/5xx 错误为 0。登录到首页 0.292 秒，新完成任务出现 2.410 秒（本地合成环境）。
- 之前完整回归及十万任务性能结果见 [本地验收记录](admin-monitor-validation.md)，不将其描述为生产负载测试。

## 日常操作

在有现有 SSH 权限的管理员电脑执行：

```powershell
ssh root@172.16.4.220 systemctl status comfy-monitor --no-pager
ssh root@172.16.4.220 systemctl stop comfy-monitor
ssh root@172.16.4.220 systemctl start comfy-monitor
ssh root@172.16.4.220 systemctl restart comfy-monitor
```

上述操作只影响监控。服务重启后需重新登录。排障查看 `journalctl -u comfy-monitor`；SQLite 同步日志仅记录数字错误码，不输出账号密码、任务原始日志或请求正文。后台即使没有浏览器访问也持续采样。

## 后续升级与回退

1. 在隔离检出中完成测试并推送提交，使用 `git archive` 导出 `monitor/`、必要文档和 LICENSE，不打包账号、数据库或日志。
2. 上传到 `/mnt/Comfyui-admin/monitor/releases/<提交号>` 新目录，并核对 SHA256；不要在现有 ComfyUI 插件工作区拉取或覆盖。
3. 若依赖变化，在独立监控 venv 安装；保存现有 `/etc/systemd/system/comfy-monitor.service`。
4. 将该 unit 的 `WorkingDirectory` 改为新发布目录，保留实际源路径、独立监控数据库路径、只读保护和访问参数。运行 `systemd-analyze verify`、`systemctl daemon-reload`、`systemctl restart comfy-monitor`。
5. 验证登录、同步进度、采样新鲜度、八实例 PID、服务重启计数和资源占用。
6. 回退时恢复上一版 unit 的发布目录和参数，daemon-reload 后仅重启监控。首次回环版备份保存在部署目录的 `comfy-monitor.loopback.service.bak`，恢复它会同时恢复隧道访问方式。旧版直接 HTTP 发布为 `0fdbe40`，不含 WAL 连接保持修复，可能再次出现可恢复的短暂读取异常。

当前监控库版本为 1。未来若有不兼容监控库迁移，升级前仅备份监控自己的数据库，并按对应版本说明恢复；不要用源调度数据库作回退目标。
