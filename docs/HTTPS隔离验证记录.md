# HTTPS 隔离验证记录

2026-12-29 · 对应[可信重建路线与恢复验收清单](可信重建路线与恢复验收清单.md)第二阶段。仅使用合成身份、临时数据库和测试证书。未连接旧机，未变更生产状态。下列记录不能用于勾选生产验收项。

## 在隔离环境复验

在仓库根目录运行。Linux 需支持非特权用户与网络命名空间，具备 Bash、iproute2、util-linux、OpenSSL 3、Nginx 和项目的 Python 依赖。实测使用 Ubuntu WSL、Nginx 1.24.0、Python 3.12.3、aiohttp 3.13.5、cryptography 51.0.1、pytest 9.2.0、pytest-asyncio 1.5.0。可通过 `AM_NGINX` 和 `PYTHON` 指定可执行文件。普通用户运行，无需加载真实服务配置。

```bash
bash tools/validate_ingress.sh --capture=fd
AM_SOAK_SECONDS=180 bash tools/validate_ingress.sh --capture=fd -rP \
  tests/test_monitor_linux.py tests/test_web_grants.py tests/test_security_http.py \
  tests/test_api_applications.py tests/test_api_keys.py tests/test_security.py
```

首条执行基础套件。第二条包含基础套件并延长四路 WSS 观察时间，`-rP` 显示通过用例的输出。将秒数改为 `1800` 可执行半小时观察。每轮独立临时目录与网络命名空间，仅启用回环。命名空间不可用时停止，不改用生产地址。证书地址不匹配的负例预期由 OpenSSL 拒绝，最终以断言和退出码判定。

Windows 发布回归使用项目 Python 3.11.15，离线页面检查需另备带 Playwright 的 Python 和 Edge。输出放到临时目录，日志与截图不提交。

```powershell
python tools/validate_port_upload.py --release-preflight --out "$env:TEMP\am-preflight.json"
python tests/browser_https_portal.py --out "$env:TEMP\am-portal"
```

## 结果与边界

- Windows 发布回归 34 组退出码均为 0。33 组 unittest 共运行 493 项，含 1 项跳过。监控 pytest 185 项通过、2 项跳过，另有 19 个子测试通过。平台跳过项在 Linux 补验，涉及 `test_connection_resources`、`test_monitor_reports` 和 `test_monitor_linux`。各套件存在重叠，结果不累加。
- Edge 离线检查通过。覆盖四个逻辑端口的申请导航、只读申请弹窗及管理页停发提示。浏览器请求由本地夹具响应，未验证真实终端证书库。
- TLS 联测使用真实 Nginx、八个合成 aiohttp 后端和临时原生 TLS 应用。覆盖 9180–9183、9191、8443 和 8444，检查来源隔离、Cookie、单次提交、跨实例历史读取、临时授权撤销和日志字段。换证测试使用临时 Nginx 验证新序列号和失败恢复，未操作宿主 systemd 服务。
- 三次 100 MiB 合成流式上传核对长度与摘要，另验超限 413 和 Range、If-Range 的 206 响应。回环吞吐只反映本机测试条件，不能推算办公网容量。

- `93f56f2` 对应的 Linux 扩展套件短测与 180 秒四路 WSS 联测均通过 74 项，后者用时 194.40 秒。首次并行运行时共享临时目录被清理导致失败，改为每轮独立目录后并行复验通过。上传速率为 756.65、796.39、811.25 MiB/s，中位数 796.39 MiB/s。
- 较早的 `feb4ad8` 在 WSL 本机回环执行四路 WSS，每路约每 5 秒发送并核对 64 KiB 二进制消息。1800 秒观察结束，1 项通过，报告 1 条警告，汇总未显示警告详情。该轮早于独立网络命名空间和只读申请改动，当前版本未做同等时长复测。

Linux 平台补测使用独立的 unittest 入口，避免混用测试模块的导入路径。此次运行 25 项通过。

```bash
PYTHONPATH="${PYTHONPATH:+$PYTHONPATH:}tests" python3 -B -m unittest tests.test_connection_resources tests.test_monitor_reports -q
```

## 尚未覆盖

未运行真实 GPU 工作流或多项目沙箱。独立认证、受管终端证明、员工设备 mTLS、设备审批撤销及实机信任测试按[企业设备准入与双向证书开发计划](企业设备准入与双向证书开发计划.md)另行验收。生产恢复仍需证据保全、可信重建、独立审计、恢复演练和三方批准。
