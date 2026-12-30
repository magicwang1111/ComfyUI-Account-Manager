# 114 正式版本及独立兼容性审查

2026 年 12 月 30 日经用户确认，以 114 当前线上状态为正式版本。`production.json` 是当前记录。`releases/` 留存原始版本清单。8 台实例实测 Worker 源码归档为 `aeca30a`，由 `472617d` 的 Worker 配合 `43f672c` 的两个供应商模块还原。另有两份文件存在换行差异。归档提交仅代表 Worker 源码，其他服务以单独采集的指纹为准。实际部署未切换至最新 main。

取得主干、独立审查和归档分支后，在 Linux 私有工作目录运行以下核对。采集实际进程清单的命令见主干的 `compatibility/README.md`。

```sh
git fetch origin main compatibility-114 audit/114-worker-20261230
git show origin/compatibility-114:production.json > production.json
REV=$(python -c 'import json;print(json.load(open("production.json"))["ref"])')
python -I scripts/compatibility.py inspect-deployment --ref "$REV" --production production.json --observations private-inventory.json
```

`crlf_lines` 按文件名记录从 1 开始的行号，`all` 表示全部换行。脚本从 Git 重建原字节并核验摘要，同时检查启动后变动、unit、入口和共享指纹。候选包始终按标准 Git 导出字节校验。

正式版本登记和独立验收分开。`acceptance` 仍为 `pending`。冻结测试仅为离线结果。核验真实运行契约和已知故障后，独立审查人才能加入 `baseline.json`，须使用相同的 `ref` 和 `versions`，并将 `production` 设为 `scripts.compatibility.digest` 对正式记录 JSON 对象计算的摘要。另须核实 `snapshots/<commit>.json`、`approvals/<commit>.json` 和 `evidence/<sha256>.json`。材料不全时禁止发布。本分支只存脱敏记录，禁止合入 main。
