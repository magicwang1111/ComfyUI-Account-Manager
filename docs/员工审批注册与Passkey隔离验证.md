# 员工审批注册与 Passkey 隔离验证

> 本文适用于静态清单中的 Passkey 设备。新员工双击工具、联合审批及设备证书登录见[员工设备一键注册与联合审批](员工设备一键注册与联合审批.md)。

2026-12-29。仅限本机隔离开发，生产保持停服。员工使用公司设备证书、设备绑定型 Passkey 和 Google 验证器。新员工账户不写入密码或密码哈希。旧账户及管理员的凭据没有自动迁移。

## 业务流程

1. 设备先获得独立测试客户端证书并进入受控清单。向员工开放的四个网页入口在 TLS 层检查客户端证书，在应用层核对清单。设备编号来自清单。Windows 和 macOS 的真实合规状态仍待独立证明。
2. 在登录页填写姓名和用户名，提交申请。当前用户名以英文字母开头，允许字母、数字、下划线，长度 3 至 32 位。同一申请重复提交返回原编号，待审时限 24 小时。申请阶段不会创建业务账号。
3. 管理员从安全中心进入「员工注册」，独立核对名册、用户名、设备编号与申请编号。使用新的 Google 动态码批准、拒绝或撤回未完成的批准。未领取时审批 10 分钟后过期。员工不需要输入注册邀请码。
4. 在原电脑刷新审批状态，确认账号，选择「创建本机通行密钥」。要求本机平台认证器、用户验证和可发现凭据，拒绝声明可备份或已备份的凭据。WebAuthn 挑战有效 120 秒，绑定设备、申请、操作和精确 HTTPS 来源。成功后才写入无密码员工记录，注册本身不签发登录会话。
5. 选择「使用本机身份登录」。通过 Passkey 后，首次按页面提示绑定 Google 验证器并保存一次性恢复码。以后每次登录仍需第二步验证，保留已有的一次性恢复码能力。既有浏览器免验证授权不能跳过该步骤。严格模式仍保留后续浏览器审批。
6. 换机或遗失时，管理员选择「重置登录凭据」。旧通行密钥、浏览器会话和未完成的身份挑战失效。保留员工 ID、业务归属和 Google MFA。员工使用原用户名在已批准的设备上重新申请。账号库中只有一条管理员记录时，该管理员可用新的 Google 动态码再次审批。员工必须在自己的电脑上输入重置前已绑定的 Google 动态码才能创建新 Passkey，此步不接受恢复码。登录时等下一组动态码。若原验证器丢失、尚未绑定或已被替换，停止自助重绑，另行核身。存在多个管理员账号时仍须由另一名管理员复核。重置不代替证书撤销、账号停用或外部授权处置。

## 隔离参数

- `deploy/220/ingress.example.json` 默认未开启新入口。在 `profile=isolated` 且 `host=127.0.0.1` 的临时配置中声明 `passkey_devices` 才启用。省略该字段沿用原有模式，空对象拒绝所有员工设备。测试用映射的键是每张设备证书 DER 的小写 SHA-256，值为唯一资产编号，如 `WIN-01` 或 `MAC-02`。配置由各进程缓存，变更文件不会自动撤销在线会话。
- 员工使用 `https://localhost:9180` 至 `9183`，RP ID 为 `localhost`。测试服务端证书需包含 `localhost` DNS 和回环 IP。管理端保持独立入口。该模式关闭旧的 8444 员工 API 密钥申请页面，禁止员工密码登录。非浏览器服务身份仍单独管理。
- 临时 Nginx 使用 `device-ca.crt` 验证设备证书，并从 `device-proxy.conf` 设置 `X-AM-Device-Proxy`。由测试夹具独立生成长随机值，应用仅使用 `device_proxy_sha256` 核对。代理覆盖外部传入的设备声明。临时文件不入库。仅适用于隔离回环测试，正式环境须使用独立可信代理通道。
- `requirements.txt` 与 `monitor/requirements.txt` 已声明 `fido2==2.3.0`。浏览器需要支持 WebAuthn JSON 接口。测试依赖、证书、模拟账号和管理员会话只在测试环境中使用。

## 可重复验证

在仓库根目录使用已安装项目依赖、pytest、pytest-asyncio 的独立 Python 环境。Windows 浏览器测试还需 Playwright 和 Edge。

```powershell
python -m pytest --rootdir=tests --confcutdir=tests -q tests/test_passkey.py tests/browser_passkey.py
python tools/validate_port_upload.py --release-preflight --out "$env:TEMP\am-passkey-reg.json"
```

Linux 环境要求见 [HTTPS 隔离验证记录](HTTPS隔离验证记录.md)。入口脚本独立创建回环命名空间和临时目录，禁止拿旧机或实际员工材料测试。

```bash
bash tools/validate_ingress.sh --capture=fd tests/test_passkey.py tests/test_monitor_linux.py \
  tests/test_web_grants.py tests/test_security_http.py tests/test_api_applications.py \
  tests/test_api_keys.py tests/test_security.py tests/test_mfa.py -rs
```

- Windows 专项 6 项通过，含同一管理员重置和复核、员工原动态码确认、重新绑定后以相同员工 ID 登录。Edge 使用虚拟平台认证器与临时 TLS，完成注册、后台审批、Google MFA 绑定和后续登录。浏览器测试直接由 aiohttp 终止 TLS，管理页面使用合成管理员会话。发布回归运行 34 组，退出码全部为 0，包含平台跳过项。
- Linux 扩展套件 86 项通过。真实 Nginx 验证四路已登记设备、无证及未登记证书，核对旧密码登录拒绝、就绪检查、原生 8444 管理员动态码审批及申请状态同步。后端使用临时应用，未启动生产 ComfyUI。

## 上线限制

尚未验证实际 Windows Hello、Touch ID、不可导出能力、平台证明和离线终端策略。部分 Mac 认证器会提供可同步凭据，当前策略会拒绝此类凭据。测试 RP ID 不能迁移到生产域名，必须在确定正式域名后重新登记。当前每人限一台、每证书限一名员工。新账号沿用现有普通员工默认权限，部门、项目及工作流授权仍需单独验收。

账号文件和 SQLite 安全库仍沿用现有插件架构。生产前仍须完成独立认证服务、受管设备证书生命周期、工作流隔离、独立审计和[可信重建验收](可信重建路线与恢复验收清单.md)。
