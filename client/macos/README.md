# Mac 管理员预装与验收

仅供管理人员使用。员工只看画布与简明使用说明。当前没有在 macOS 上构建、签名或实机验收，禁止正式分发。普通 ZIP 内为源码，不含可安装的签名应用。

## 一次性准备

- 在受管 Mac 上由 IT 部署原员工身份、限定用途的 HTTPS 信任及 Comfy AM。员工不运行安装脚本。现存 `register.command.in` 曾经生成可导出的临时材料，单凭这种登记或导入时的 `-x` 不具备纳入受管证明清单的依据。独立核对不可迁移私钥、证书来源、设备与员工归属后才能放行。若现有设备不符合要求，停止，安排受控换证和重新登记。
- 目标为 macOS 13 及以上。构建机需要 Xcode、公司受信的签名身份、匹配 `com.comfyam.employee` 的描述文件和签名授权配置，允许该应用使用独立的数据保护钥匙串访问组。不得与其他应用共享此组。沿用签名团队和访问组以便升级后继续读取。仅接受唯一可用的 `MAC-` 员工证书，私钥属性缺失、非持久或可导出均停止。
- 从获批提交导出客户端，在构建机运行 `bash macos/build.sh "$OUT" "$SIGNING_ID" "$ENTITLEMENTS" "$PROFILE"`。输出包含通用应用及两份中间文件。只分发经 IT 签名、按公司要求公证且通过 Gatekeeper 验证的 `Comfy AM.app`，目标为 `/Applications/Comfy AM.app`。确保安装路径受管理员保护、两个协议已注册且归属该应用。禁止关闭系统安全检查或允许任意脚本访问钥匙串。
- 在 IT 管理的 Python 3.10+ 环境离线安装同一提交的客户端。预装 pip、setuptools 65+、wheel，在客户端目录执行 `python3 -m pip install --no-index --no-deps --no-build-isolation --upgrade .`。确保员工终端、Codex 和 Claude Code 可调用 `comfy-am`，按需向 `.agents/skills/` 和 `.claude/skills/` 同步 `skills/comfy-am`。应用和 CLI 均由管理员预装及更新。

## 验收

1. 仅在断外网的独立 Mac 验收网络，将测试入口布置在与客户端固定地址一致的隔离网段，先核实没有到生产的路由。使用测试 CA、合成身份及独立登记。确认钥匙串权限、应用签名、证书私钥属性和 TLS。禁止把合成证书用于正式服务。
2. 有资格的员工点击「申请 API」并验证，浏览器仅唤起 `comfy-am://activate`。签名应用用 mTLS 领取，将凭据和证书摘要写入 `WhenUnlockedThisDeviceOnly`，禁止同步。确认 `/am/api/me` 成功后页面显示已开通。检查错误设备、拒绝唤起、窗口超时和证书歧义。页面「验证连接」仅调用 `comfy-am-check://status`。
3. 重启、网页退出后，验证 `comfy-am doctor --json`、节点发现、原件上传、无付费生成、断线恢复和下载。授权仅在钥匙串中，业务日志位于 `~/Library/Application Support/ComfyAM/jobs.sqlite3`。本机组件通过标准输入接收请求，不传递密钥给 CLI。
4. 两部实体 Mac 处于同一出口 IP，使用企业批准的设备测试流程验证凭据不可迁移，确认旧证书、撤销、换网时请求全部拒绝。实测前禁止将 CLI 适配测试、网页模拟或 Swift 语法检查视作通过。
