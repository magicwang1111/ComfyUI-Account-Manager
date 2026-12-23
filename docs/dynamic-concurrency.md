# API 动态并发

`config.json` 中的 `dynamic_concurrency` 默认关闭。所有领取任务的实例需要使用相同配置，修改配置后随实例重启生效。

```json
{
  "dynamic_concurrency": {
    "enabled": true,
    "base_limit": 2,
    "burst_limit": 6,
    "reserved_workers": 2,
    "min_available_memory_gib": 6,
    "max_load_per_cpu": 0.85,
    "max_cpu_percent": 80,
    "resume_cpu_percent": 70
  }
}
```

## 领取规则

仅普通账号的 API 任务可以借用。单独设置的账号上限依旧按所有资源池正在运行的任务总数计算。管理员、GPU 任务和未分类任务沿用原规则。升级前提交的任务没有可验证的管理员标记，沿用入队时的固定上限。

每次领取在同一个 SQLite 写事务中统计心跳有效、未隔离、未暂停的 API 和通用实例。资源充足时，普通账号上限为 `max(base_limit, min(burst_limit, 实例数 - reserved_workers))`。预留名额限制单个账号的占用，其他账号仍能使用。基础上限不保证立即有可用实例。

优先领取当前运行数较少的账号的任务，同等条件按优先级及入队顺序排列。8 个实例空闲且各账号同时提交足量任务时，1 至 4 个普通账号可分别得到 6、4+4、3+3+2、2+2+2+2 个名额。后加入的账号优先获得后续释放的名额。已运行的任务不会被抢占。云端等待不计入运行数，恢复后重新竞争名额。

有排队任务时，每个实例在数据库写事务外采样，结果缓存 2 秒。按 100 毫秒窗口测量整机 CPU 使用率，达到 80% 时暂停新增借用，低于 70% 时解除 CPU 限制。两者之间保留该实例上次的 CPU 限制状态。可用内存少于 6 GiB、1 分钟系统平均负载除以逻辑 CPU 数达到 0.85，或采样失败时，按基础上限领取。0.85 是归一化负载阈值，不是 CPU 使用率。全部条件满足后自动恢复借用。

## 验证和回退

在仓库根目录运行 `python -m unittest tests.test_dynamic_concurrency tests.test_scheduler_store`。管理页的普通账号行显示基础值与最高值，单独设置的账号显示固定总并发。

关闭 `enabled` 并重启实例即可恢复入队时的固定上限。无需清空队列或删除新增的 `api_burst_eligible` 列。
