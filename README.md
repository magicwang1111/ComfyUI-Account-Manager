# 114 正式版本及独立兼容性审查

## 当前正式版本

2026 年 12 月 30 日 19:03，114 已切换到主干 `54bff6a` 的共享调度器和策略服务。普通 API 用户基础并发为 2，资源允许时最高为 6。已释放端口的外部等待和回队待恢复任务不占执行名额，供应商在途请求可能超过 6。八个执行进程保留 `3f2210b` 的挂载，源码与候选一致，进程和心跳均已核验。员工网关、监控和供应商服务保持原版本。

切换时保留的两个任务均已完成，各交付一次。独立审批与发布检查使用审查提交 `9674a9b`，切换前基线为 `3f2210b`。`releases/54bff6adf202669c002bbb7fc91f437229363e9b.json` 记录实测并发、进程、回退目录、启动后的短暂重试及核验结果。后续发布自动启动独立审查代理，逐版核实差异和证据。

## 历史发布

2026 年 12 月 30 日，114 的 8180–8187、员工网关和前端已更新至主干 `3f2210b`。8 台均已通过 PNG 执行、结果取回、释放、心跳和实际挂载核验。`production.json` 和 `baseline.json` 记录验收后的正式版本。`releases/3f2210bbc0c8ebfceb92ed47d55e2683785cf2af.json` 保存两阶段门禁、回退位置、上传验收结果和服务健康检查。共享迁移的独立审查提交为 `b02a0332099a201c6e5146e3faa3571116bb2908`，首批 Worker 审批为 `082fa55`，上一正式版为 `1a7de03`。

114 浏览器直传原图，保留视频压缩。服务端按原图像素无损存为 PNG，并清理元数据。新增图片尺寸、文件大小和参考图解码超限提示。网关已正常重启，原页面需刷新并重新登录。管理员监控、策略、调度器和供应商服务未切换。后续正式版自动启动独立审查代理，按版本重新验收。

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
