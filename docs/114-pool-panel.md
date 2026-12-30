# 114 共享工作区的端口与上传面板

## 数据口径

`#administration` 读取工作区归属与未过期的 443 员工会话。端口为 8179 加工作区编号，范围为 8180–8187。任务可以转交其他实例执行。一个账号固定分配一个工作区，多个工作区可以在同一端口。最近 5 分钟有活动的账号计为在线，其余有效会话计为空闲。管理员的画布身份单独显示，8191 管理会话不计入。分配表不可读时明确报错。

共享模式停用旧租约的额度、释放和清理操作。下线会结束所选账号在 443 上的画布会话，未保存的编辑可能丢失。服务端复核账号、归属端口及会话创建时间，并记录审计事件。保留工作区映射、已提交任务、调度并发设置、设备登记与管理员会话。非共享模式继续使用原租约逻辑。

`#uploads` 统计通过员工网关进入的图片、视频和音频。网关在原有流转发时计量请求体，不重新读取文件。实例在内部响应头 `X-AM-File-Bytes` 中返回转换前的文件长度，网关读取后丢弃该头。文件速度为原文件长度除以网关读取请求体的时间，包含缓冲影响。扩展名来自保存后的格式。若旧实例未报告大小，成功数仍增加，大小及文件速度未知。网关不记录文件名、原始媒体、账号凭据或 IP。

网关每 2 秒批量落盘，在 12 秒内未见心跳时展示异常。监控关闭或配置未就绪时仍转发上传。存储失败时保留有界重试队列，出错和丢弃单独计数。历史查询合并网关、旧采集库与 `legacy-uploads`，最多 2000 条。采集中断期间的速度和失败记录无法从输入目录重建。

## 发布边界与回退

- 按项目 `AGENTS.md` 和 `compatibility/README.md` 核验独立稳定基线、运行契约、共享服务变化与新旧双向恢复。通过门禁后只从已同步的 main 提交取文件。网关、监控、策略服务与前端需要单独的共享服务发布评审。`deploy/stage_114_pool.py` 的 `PORTAL` 清单只负责包含依赖，Worker 滚动更新不会安装共享组件。
- 共享变更包括 `am114-policy` 的 `monitor/policy_service.py`、`am114-monitor` 与 `am114-staff` 共用的 `monitor/` 模块、`monitor/static/app.js` 和 `account-manager-web/administration.*`。旧插件 `utils/upload_monitor.py` 与 `monitor/upload_metrics.py` 必须成对分发。
- 114 池环境中策略服务和员工入口已使用 `AM114_POOL=1`。本次还需给 **am114-monitor.service** 启用 `AM114_POOL=1` 并保留 `AM_POLICY_SOCKET`。隔离验证时确认工作区分配库只读可见。监控进程只同步 `upload_` 设置到 `/var/lib/am114-monitor/gateway-uploads/settings.json`，员工入口继续禁止访问策略套接字。先验证策略读取及配置落盘，再验证员工入口心跳、成功及失败样本、明细和筛选。共享服务重启前需评估现有登录及正在上传的请求。
- 正式实例仅允许走受审查的 `rolling-update`。旧新组合均须保持上传响应 JSON 一致，内部计量头不得出现在浏览器响应中。逐台核验 8180–8187 的原始字节数和工作区归属，繁忙实例按发布规范跳过。只在验收通过后确认整个面板恢复。
- 回退时保留 `gateway-uploads` 及旧历史。按审查记录恢复共享组件、环境变量和对应版本的采集代码。实例回退遵循逐台保护规则。无需恢复整库、修改账号映射或重发任务。

## 隔离验证

Linux 在 ComfyUI 目录结构下使用 `python -m pytest --rootdir=tests --confcutdir=tests -q tests/test_pool_panel.py tests/test_local_policy.py tests/test_port_upload.py tests/test_monitor_administration.py tests/test_canvas_media.py`。使用与 114 一致的 FFmpeg 和 FFprobe。浏览器测试在有 Edge 和 Playwright 的环境中从项目根目录运行 `python tests/pool_panel_browser.py --out <截图目录>`，需将根目录和 `tests` 加入 `PYTHONPATH`。测试使用临时账号和本机回环服务。
