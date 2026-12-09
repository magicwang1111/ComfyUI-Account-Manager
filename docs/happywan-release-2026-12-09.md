# HappyWan 正式模型上线验证

节点插件提交 `847d929`：独立 HappyWan 节点新增 `happywan`、`happywan-prime`，保留旧工作流内部节点 ID。Wan3 的 `wan3.0-video` / `wan3.0-video-prime` 映射不变。两类节点统一读取 `provider`；HappyWan 暂仅接入已验证的百炼，其他供应商在提交前明确报错，不隐式改用百炼。

Account Manager 提交 `ef801ce`：付费调用指纹区分 HappyWan 标准版与 Prime，保留旧版请求指纹兼容。跨 worker 恢复继续按原台账供应商处理，配置切换不触发重新提交。

验证：

- 本地节点测试 134 项、适配器测试 25 项、真实执行器端到端测试 10 项通过。
- 220 部署前 13 组测试共 207 项通过；全部使用本地模拟供应商，未额外提交付费任务。
- 独立 HappyWan 客户端实际百炼任务 `cdf50f67-d0f5-495d-b249-f30ecc888637`、`84487cff-3ccc-4d92-a20b-802d6205fc2f` 均成功；下载成品通过 ffprobe 校验，均为 H.264、854×480、24 fps、约 2 秒。
- 当前 OPC 账号模型目录未列出 HappyWan，实测 `qwen/happywan/v1`、`qwen/happywan-prime/v1` 均被 403 拒绝，裸模型名被 400 拒绝，均无 task_id。此结论仅适用于当前账号及测试代码。
- 220 的百炼密钥和工作空间与实测配置一致；有效 `config.local.json` 的 `provider` 已从 `opc` 改为 `bailian`，其余配置保留。

部署备份、原版本、配置、测试及重启日志保存于服务器 `/mnt/Comfyui-admin/deploy-happywan-20261209/`，目录权限 700。用户要求白天快速更新，后续实例采用 10 秒健康观察、无连接排空等待，仍逐个等待任务结束。8180、8181 首次重启健康检查出现登录页超时后暂停，随后均在八端口 HTTP 与心跳复查正常后继续剩余端口。

最终验收：8180–8187 全部完成更新，24 个生成节点接口（三种节点 × 八端口）均显示 `happywan` / `happywan-prime`；八端口 HTTP、心跳及 Wan 异步启用日志通过，两个插件均无导入失败，调度暂停标记为零。升级后的百炼调用已有两条成功；观察期间完成任务 5 条、失败 1 条，失败消息为 `ImageResizeKJv2.resize() missing 1 required positional argument: 'image'`，属于工作流图片输入缺失。最终结果保存在部署目录的 `verification.json` 与 `manifest.json`。
