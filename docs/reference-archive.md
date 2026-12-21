# 模型输入归档

在 scheduler.sqlite3 同目录放置 reference_archive.json，并启用现有 cloud_archive。以下为配置示例。

```json
{"root":"/mnt/Comfyui-admin/reference-archive","base_url":"http://comfyui.example:8180","reserve_gib":32}
```

所有实例和导出程序共用一个 root。请选择不随 input 清理的私有目录。base_url 指向可登录 ComfyUI 的固定入口，支持 HTTPS 时优先使用 HTTPS。

模型插件在编码或上传图片和视频时调用可选的 account_manager_reference 回调。文件按 SHA-256 去重，临时文件和 references.sqlite3 保存在 root。后台进程向现有 OSS 桶的 `<prefix>/private/references/<server_id>/` 写入私有对象，核对上传长度后清理本地副本。保留索引和 OSS 对象，否则旧表链接失效。请勿配置覆盖该路径的公开读取策略或短期生命周期规则。

CSV 只写固定链接。管理员登录后打开链接，服务端签发 15 分钟的读取地址。上传未完成返回 503。非管理员无权查看。直接 URL 按现有远程媒体下载规则抓取，上限 512 MiB。过期、不可达、无可读文件的第三方资产 ID 和纯草稿无法补全。旧任务不会扫描 input 补传。预处理视频可作为输入链接，独立结果跳过 Video Preprocess Preview。分段和拼接各列一行。

检查 `SELECT ready, count(*), max(attempts) FROM objects GROUP BY ready` 及服务日志中的 `Reference` 错误。待上传记录按退避时间重试，进程退出后租约最长 30 分钟。空间不足或读取失败会记录日志，生成继续执行。配置移走并滚动重启即可停用新归档及链接服务，保留独立数据库与 OSS 对象便于恢复。

原有四列报表继续使用 `python3 export_oss_task_summary.py`。独立九列明细使用 `python3 export_oss_task_details.py`，默认文件名以 `_detail.csv` 结尾。两个脚本均保留上一自然周口径并支持 --output。
