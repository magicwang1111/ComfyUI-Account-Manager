# 账号安全上线与恢复

## 220 离线发布

停机维护期间使用 `tools/stage_security_220.py --previous 旧版短提交号 --revision 新版短提交号`。脚本校验发布内容和停机状态，备份 systemd 单元，切换监控目录并允许写入 `security-data`。脚本不启动服务。数据库修复完成且可以恢复业务后，先在隔离环境验证，再用一个空闲实例灰度，核对登录、编辑器、素材、任务事件与结果回收后逐个启动其余实例。避免同时运行新旧认证版本。

安全库位于账号文件旁的 `security-data/security.sqlite3`，审计导出在 `security-data/security-audit`。TOTP 主密钥位于 `security-keys/totp.key`。两者应分开加密备份，限制读取权限。不要复制到 Git、普通配置包或日志中，丢失主密钥后不能从数据库还原验证器。八个进程和独立后台必须指向同一份用户文件。新主机先执行 `python tools/mfa_console.py init`。不需要接入 Google 服务。

## 首次启用

1. 检查服务器 `timedatectl show -p NTPSynchronized`。浏览器连接必须使用可信 HTTPS 或经过验证的加密隧道，尤其是显示绑定二维码和恢复码时。HTTP 无法保护传输中的密码、动态码、绑定密钥和 Cookie。代理必须清洗来源头，只有实际管理的代理地址才加入可信代理列表。
2. 所有人（含管理员）默认首次输入正确密码后直接显示二维码。用手机 Google Authenticator 添加账号并扫描，输入 6 位动态码，保存 10 个恢复码。未完成验证时没有业务会话。知道密码的人可能抢先绑定，灰度时先通过受控通道完成管理员绑定，核实疑似泄露账号并更新密码，再扩大范围。
3. 安全中心可关闭首次自助扫码。已有有效绑定码的账号优先使用绑定码。重置后必须使用绑定码。管理员重置需在服务器交互终端核实身份后执行以下命令，15 分钟内完成扫码。仅在关闭自助绑定且尚未绑定时用 `invite` 代替 `reset`。

```sh
cd /mnt/ComfyUI/custom_nodes/ComfyUI-Account-Manager
/mnt/miniconda/envs/comfyui/bin/python tools/mfa_console.py reset 管理员账号
```

4. 安全中心的身份验证器页面可发放员工绑定码。发放、重置和调整关键认证策略需要管理员新的动态码。通过已确认的渠道单独转交。一次性绑定码不得同账号密码一起发送。普通账号默认只保留一个在线会话和一个可信浏览器。新浏览器验证成功时，旧会话失效，旧浏览器也会失去免验证资格。未完成的新登录不影响原会话。管理员可同时登录后台和多个编辑器，不受普通账号会话和设备数量限制，每次新登录仍须二次验证。员工可以在登录时选择记住设备。更换来源、修改密码、设备过期或清退后可能需要重新登录。登录页可选择使用新动态码更新恢复码。
5. 默认全部账号强制 MFA。旧 JWT 没有新会话记录，不能继续访问。调度任务和 Agent 委托保留原有签名及范围限制。观察模式仍强制登录、MFA、手动禁用、登录冷却和 IP 规则。正式模式额外执行每实例请求、并发和空闲回收限制。紧急模式拒绝普通用户访问。WebSocket 每 3 秒复验，已开始的数据传输不强行中断。
6. 程序化访问默认关闭。专用提交另有 `prompt_enabled=0`，`python tools/direct_mode.py status` 可离线核查。个人 Token 签发固定关闭。启用单一开关不会恢复整条程序化调用链。网页上传和运行通过现有页面及 WebSocket 票据校验，结果预览沿用归属检查。设备 Cookie 可复制，不能证明硬件身份。

## 验证与回退

- 使用临时账号执行 `python -m pytest --confcutdir=tests tests/test_security.py tests/test_security_http.py tests/test_mfa.py tests/test_monitor_http.py`。连接测试单独执行 `python -m unittest tests.test_http_connections`。Linux 后台进程重启测试使用 `tests/test_monitor_linux.py`。不向第三方提交任务。
- 在单实例灰度中检查安全中心的路由清单与事件、浏览器同源、端口租约、历史和 Range 预览。未分类插件已纳入登录检查，插件自己的资源语义仍需逐项确认。空闲回收依赖启用连接监控和已验证的 aiohttp 3.13.5 请求完成语义。其他版本保留连接。
- 出现异常时保留独立安全库、密钥与审计日志，在停机状态核对版本。旧单元保存在 `/mnt/Comfyui-admin/monitor/deployments/unit-before-security-新版短提交号`。插件和后台应配套回退。旧版本不强制 MFA，不应将其直接暴露给员工网络。不得用空库或删除密钥恢复登录。
