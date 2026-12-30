# 114 正式版本及独立兼容性审查

## 共享服务已切换，Worker 正在滚动

114 员工网关和前端已独立切换至 `3f2210b`。首次审批和切换前的运行基线保存在 `082fa559569ac1d5fb1250f762ca5371200c39e0`。`migrations/3f2210bbc0c8ebfceb92ed47d55e2683785cf2af.json` 记录切换前后实测指纹及各实例版本。8184 仍在等待视频回传，沿用旧版 Worker，其他 7 台已通过新版本 PNG 探针。过渡期间 `production.json` 的 Worker 字段表示回退基线，当前池内各端口以迁移清单为准。后续发布自动启动独立审查代理，按每个版本重新核验。

## 历史发布

2026 年 12 月 30 日，114 的 8180–8187 已逐台切换至主干 `1a7de03`。策略、管理员监控、员工网关和调度器分别完成切换。`releases/1a7de032ecf75988b3653c8603ddfe90b5b20eaa.json` 保存文件摘要、回退点、门禁结果和维护窗口。旧网关停机超时，由 systemd 终止，员工需要重新登录。新的上传监控已启用。

原线上版本经用户确认作为本次升级的起点。切换前的 `production.json`、`baseline.json` 及本次发布审批在独立审查提交 `6df64abc5616ae23e866346957f73005dccebee7`。当时 8 台实例实测 Worker 源码归档为 `aeca30a`，由 `472617d` 的 Worker 配合 `43f672c` 的两个供应商模块还原。另有两份文件存在换行差异。归档提交仅代表 Worker 源码，其他服务以单独采集的指纹为准。实际切换以 releases 下的部署核验为准。

取得主干、独立审查和归档分支后，在 Linux 私有工作目录运行以下核对。采集实际进程清单的命令见主干的 `compatibility/README.md`。

```sh
git fetch origin main compatibility-114 audit/114-worker-20261230
git show origin/compatibility-114:production.json > production.json
REV=$(python -c 'import json;print(json.load(open("production.json"))["ref"])')
python -I scripts/compatibility.py inspect-deployment --ref "$REV" --production production.json --observations private-inventory.json
```

`crlf_lines` 按文件名记录从 1 开始的行号，`all` 表示全部换行。脚本从 Git 重建原字节并核验摘要，同时检查启动后变动、unit、入口和共享指纹。候选包始终按标准 Git 导出字节校验。

独立代理已复核 aeca30a 实际基线、1a7de03 候选快照及 15 项验收证据。仅允许 VHS_LoadImagePath 扩展名枚举排序变化。本次审批绑定切换前的基线和共享服务指纹，复核请从该审查提交读取历史快照和证据。后续候选必须针对新基线重新验收并独立审批。共享服务单独发布。禁止合并本分支到 main。
