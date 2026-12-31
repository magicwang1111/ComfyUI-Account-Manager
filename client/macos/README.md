# Mac 免安装版构建与验收

员工使用同一个签名包。管理员只在安全中心为合规的现有员工开资格。无人需要逐台安装 API 软件。当前仍缺 macOS 构建、签名、公证和真机验收，禁止正式分发。

## 发布构建

1. 按现有发布规则从批准的提交用 `scripts/package_employee_client.py` 导出客户端源码 ZIP 并核验摘要，在隔离构建机解压。此源码包不可分发给 Mac 员工。目标为 macOS 13 及以上，构建机需要 Xcode、通用架构 Python 3.10+、支持 universal2 的 PyInstaller 6、Developer ID 签名身份、匹配 `com.comfyam.employee` 的描述文件与钥匙串授权配置。记录实际工具版本、依赖摘要及源提交。仅原生应用具有独立的钥匙串访问组，升级沿用签名团队与访问组。
2. 在客户端源码目录运行 `bash macos/build.sh "$OUT" "$SIGNING_ID" "$ENTITLEMENTS" "$PROFILE"`，使用新输出目录。脚本编译通用应用，内置 CLI、Python 运行环境、SDK、Skill、无付费示例和 REVISION。命令行从同一包调用原生组件。仅使用批准的签名与公证流程，独立核实签名团队、授权和公证票据。脚本不自动提交公证。
3. 公证并装订票据后运行 `bash macos/build.sh archive "$OUT"`。它检查签名、票据与 Gatekeeper，生成 `comfy-am-mac.zip` 和 SHA-256。归档只包含 Comfy AM.app。核对包内没有私钥、Key、个人记录、签名材料源文件或测试身份。
4. 正式发布须另获批准。将批准的归档作为只读共享发布文件 `client/comfy-am-mac.zip` 纳入 443 员工网关清单，独立设置 `AM114_MAC_SHA256` 为其小写 SHA-256。未提供或不一致时，Mac 网页申请在消耗验证码前停止。网关缓存一份已验证包的字节，压测计入其内存。回退时还原对应版本和摘要。禁止用源码包或测试包代替。

## 设备和隔离验收

- 沿用已有网页登录所需的系统信任和员工证书。必须具备独立可信的不可迁移证明和有效登记。旧 `register.command.in` 曾使用可导出的临时材料，不能仅凭导入参数或客户端自报放行。不符合要求的设备拒绝申请，不能把缺少设备证明改成仅校验 IP。
- 仅在与正式服务无路由的独立验收网络中模拟固定域址，使用测试 CA、合成员工和独立设备登记。两种处理器分别在无 Python、无旧客户端、无管理员权限的 Mac 上，用 Safari 及 Chromium 验证画布申请、下载、系统解压、打开、钥匙串授权、应用路径随机化、断线后重新下载、重复打开与过期。不得移除隔离属性或关闭 Gatekeeper。
- 员工双击应用触发 mTLS 领取，本机 `WhenUnlockedThisDeviceOnly` 项禁止同步，随后 `/am/api/me` 确认。网页只能下载统一包和读取状态。认证成功后验证再次打开、移动、撤销与升级。确认没有重复签发。CLI 与 SDK 的请求记录在 `~/Library/Application Support/ComfyAM/jobs.sqlite3`。
- 从已验签应用运行 `Contents/MacOS/comfy-am doctor --json`。验证网页退出和重启后查询节点、上传、无付费执行、恢复与下载。通过两台同出口 IP 的实体 Mac 验证复制应用、普通配置或凭据无法转移授权。检查证书歧义、撤销、换网和不可信包均被拒绝。浏览器下载模拟与语法检查不能替代上述验收。
