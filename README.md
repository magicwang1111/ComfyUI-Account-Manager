# ComfyUI Account Manager

[中文使用文档：30实例全局调度](docs/30实例全局调度中文使用文档.md)

[独立管理员监控看板：启动、只读安全边界与部署说明](docs/admin-monitor.md) · 默认本地端口 `8191`，使用 `python -m monitor` 独立运行。

ComfyUI Account Manager adds login, admin-managed user registration, API token generation, IP filtering, and per-account asset isolation to ComfyUI through a custom node extension.

## Features

- Admin-first setup with managed user registration.
- JWT cookie or bearer-token authentication for ComfyUI routes.
- Per-account input, temp, output, queue, and history isolation.
- Task lists read compact history in a background thread; full workflow and error inputs remain available in task details.
- Same-origin browser requests avoid DNS lookups, and loopback checks run in a background thread while retaining cross-site protection.
- Per-account image/video asset visibility for generated outputs and uploaded assets.
- Admin accounts can inspect all account assets, including legacy public assets.
- Optional IP allow/deny lists, login timeout protection, HTTPS enforcement, and ComfyUI Manager admin-only access.

## Install

```bash
cd ComfyUI/custom_nodes
git clone https://github.com/magicwang1111/ComfyUI-Account-Manager
cd ComfyUI-Account-Manager
pip install -r requirements.txt
```

Restart ComfyUI, open the Web UI, and register the first account. The first registered account becomes the administrator.

## Configuration

Edit `config.json` before starting ComfyUI.

```json
{
  "secret_key_env": "SECRET_KEY",
  "secret_key_file": "secret_key.txt",
  "users_db": "users_db.json",
  "history_db": "history.sqlite3",
  "distributed_queue_enabled": true,
  "scheduler_db": "scheduler.sqlite3",
  "max_concurrent_jobs_per_user": 6,
  "admin_concurrency_limit": 0,
  "resource_concurrency_limits": {
    "gpu": 2,
    "api": 5
  },
  "gpu_node_types": [
    "CheckpointLoaderSimple",
    "UNETLoader",
    "KSampler",
    "SamplerCustomAdvanced",
    "UpscaleModelLoader",
    "ImageUpscaleWithModel",
    "MiniMaxH3TurboSampler"
  ],
  "worker_heartbeat_seconds": 5,
  "worker_stale_seconds": 60,
  "scheduler_secret_file": "scheduler_secret.txt",
  "access_token_expiration_hours": 8760,
  "max_access_token_expiration_hours": 8760,
  "log": "account_manager.log",
  "log_levels": ["INFO"],
  "whitelist": "whitelist.txt",
  "blacklist": "blacklist.txt",
  "blacklist_after_attempts": 0,
  "free_memory_on_logout": false,
  "force_https": false,
  "separate_users": true,
  "manager_admin_only": true
}
```

`separate_users` enables account-specific inputs, outputs, queue history, and asset visibility. The older misspelled `seperate_users` key is still accepted for compatibility, but new installs should use `separate_users`.

`manage_comfyui.sh` enables the built-in Node Manager on every worker. Keep
`manager_admin_only: true` so only administrators can install or update custom
node code.

`distributed_queue_enabled` lets multiple ComfyUI processes share one validated
prompt queue. Every process must use the same Account Manager directory and must
set `ACCOUNT_MANAGER_INSTANCE_PORT` to its actual listen port. Ordinary accounts
can run up to `max_concurrent_jobs_per_user` prompts across the whole worker
pool; additional prompts stay queued. `admin_concurrency_limit: 0` makes the
administrator exempt from this execution limit.

When `gpu_node_types` is non-empty, Account Manager scans the submitted API
prompt once at the shared queue boundary. A workflow containing any listed
`class_type` is stored as a `gpu` job; every other workflow is stored as an
`api` job. No custom node changes are required. Mixed workflows are classified
as `gpu`. `resource_concurrency_limits` sets the per-account limit for each
pool, while the number of live workers in that pool remains the global physical
capacity. A worker declares its pool with `ACCOUNT_MANAGER_WORKER_CLASS=gpu`
or `ACCOUNT_MANAGER_WORKER_CLASS=api`. If these resource settings and the
worker variable are omitted, the original single-pool behavior remains active.

The included `manage_comfyui.sh` starts 42 workers on ports 6006-6047 by
default. Ports 6006 and 6008 are dedicated GPU workers, one per physical GPU,
and the remaining 40 use `--cpu` for API workflows. Override `GPU_COUNT`,
`GPU_WORKER_COUNT`, and `GPU_WORKER_INDICES` when the host layout differs. Every worker keeps
`--enable-assets` and receives its own ComfyUI asset database. Account Manager
keeps the queue, history, ownership metadata, and cross-worker event routing in
shared plugin-managed storage.

Every instance started by `manage_comfyui.sh` also streams stdout and stderr to
`logs/instances/<port>/<startup-time>.log` inside the Account Manager directory.
The tmux console remains usable. When a distributed job is claimed, its worker
port, log file, and starting byte offset are stored in `scheduler.sqlite3`; the
ending offset is added when the job finishes. This keeps large log text out of
SQLite while providing a durable one-to-one job/log index.
Completed job excerpts are also stored in the separate `scheduler_job_logs`
table inside `scheduler.sqlite3` (up to 1 MiB per job). This keeps the hot
scheduler row small while allowing `job-logs JOB_ID` to read the saved excerpt
directly from the database. Start/end line numbers are included in `--status`.

```bash
# Last 200 lines for the latest run on port 6006
./manage_comfyui.sh logs 6006

# Follow an instance in real time
./manage_comfyui.sh logs --follow 6006

# Show only the log bytes associated with one job
./manage_comfyui.sh job-logs cc8f0bef-6783-4367-a7bb-776c6f90ec8d

# Follow that job until it reaches a terminal state
./manage_comfyui.sh job-logs --follow cc8f0bef-6783-4367-a7bb-776c6f90ec8d

# Inspect its status, ports, file, and byte offsets
./manage_comfyui.sh job-logs --status cc8f0bef-6783-4367-a7bb-776c6f90ec8d
```

## OSS cloud archive

Completed and failed distributed jobs can be archived asynchronously to Aliyun
OSS. The archive keeps public media objects separate from a private, gzip-encoded
`manifest.json.gz` containing a pretty-printed `manifest.json` with the prompt's
related scheduler/history SQLite rows.
It supports stable per-server IDs, cross-process SQLite leases, exactly three
outer attempts, and controlled historical backfill:

```bash
./manage_comfyui.sh cloud-backfill --dry-run --prompt-id PROMPT_ID
```

See [docs/OSS云归档使用文档.md](docs/OSS云归档使用文档.md) for credentials,
configuration, Bucket Policy boundaries, SQL status queries, recovery, and
deployment validation. Never commit OSS credentials to this repository.

Jobs submitted before this version have no byte-offset metadata. Their port and
time range remain available in the existing scheduler row, but cannot be
retroactively sliced with byte-level accuracy.

Completed generation history is persisted in `history.sqlite3` and restored when ComfyUI restarts. The history database keeps the same 10,000-item limit as ComfyUI's in-memory history.

Temporary preview images, videos, and audio referenced by completed history are linked into the user's persistent output folder and registered in ComfyUI's asset database before the history entry is saved. This keeps Job Queue previews and Media Assets available after refreshes and restarts.

When another custom node uses an external temp directory, Account Manager resolves the exact source path from the authenticated asset reference instead of assuming ComfyUI's default temp root.

ComfyUI's optional Assets panel is separate from queue history and requires starting ComfyUI with `--enable-assets`.

## Browser refresh after restart

Account Manager checks the server's startup revision when the WebSocket reconnects,
the browser comes online, or a tab becomes visible. A newer revision triggers one
refresh per browser tab. There is no periodic polling or ComfyUI core change.
Existing browser pages must be manually refreshed once after installing this feature.

Before refreshing, open workflows are backed up in that tab's `sessionStorage`.
Backup serializes the graph directly, without running API prompt serializers;
inactive tabs that have not loaded yet are loaded before backup.
After reload, original workflow paths identify tabs already restored by ComfyUI;
view changes do not create duplicate tabs. Missing drafts and pending edits are
restored under their original paths and tab order without overwriting saved files.
Backups from older versions are matched by graph identity and content. Backups are bound
to the authenticated account. If backup or recovery fails, automatic refresh pauses
and displays a warning so the user can save manually. This protects graph edits;
it does not preserve transient dialogs or file uploads in progress.

`manage_comfyui.sh restart all` assigns one revision to all workers in that batch.
For rolling restarts across separate commands, use the same nanosecond timestamp:

```bash
export ACCOUNT_MANAGER_FRONTEND_REVISION="$(date -u +%s%N)"
./manage_comfyui.sh restart 1 2
./manage_comfyui.sh restart 3 4
unset ACCOUNT_MANAGER_FRONTEND_REVISION
```

Use a new timestamp for each deployment. Old workers' revisions are ignored to avoid
refresh loops. Direct single-process starts generate a revision automatically;
other multi-process launchers must supply a shared revision through this environment
variable. Extension scripts and helper scripts revalidate their browser cache on
reload. Only the refresh extension has a versioned URL, preserving other plugins'
module identities and relative imports. A reverse proxy must honor these cache headers.

When the connection drops, the page displays “服务器连接已断开，正在等待恢复”
once and waits without refreshing. Reconnecting clears the notice and checks the
frontend revision again. Load the updated script while the server is available
before testing a shutdown; an already open page keeps its previously loaded code.

## Interrupted API task recovery

With the distributed queue enabled, successful asynchronous submissions made through
the audited `requests`/`httpx` clients create encrypted recovery checkpoints. After a
job becomes `worker_lost`, a single recovery worker queries the original task ID,
saves returned videos under the owner's output directory, and adds them to that
owner's history. It never resubmits generation or runs downstream workflow nodes;
the history remains failed with an explicit recovery message. The original Job Queue
card provides a “查看已恢复视频” button to view recovered videos, including outputs
already recovered before this button was added. This UI is supplied by the extension;
no ComfyUI core or bundled frontend files need to be modified.

Supported protocols are Seedance Ark, Wan OPC/Vapeur, and Kling official/Vapeur video
endpoints using bearer authentication. Other protocols, synchronous calls, and old
submissions without checkpoints are not automatically recovered. Short-lived bearer
tokens must still be valid; expired credentials or missing tasks require manual lookup.

Network/download failures retry with backoff, stopping after 20 consecutive failures
or seven days since submission. Keep the scheduler database, history database,
internal signing secret, and shared output directory across restarts. The secret is
needed to decrypt pending query credentials; terminal checkpoints discard credentials.
Multiple workers must share these paths and support the recovery file lock.

Recovery queries reuse the original API endpoint and system proxy routing. When a
configured HTTP(S) proxy uses Fake-IP DNS, media address validation checks the
hostname through AliDNS over HTTPS; private addresses remain blocked.

## API Access

Authenticated API calls can include either:

- `Authorization: Bearer <jwt>`
- a cookie named `jwt_token`

### Register

`POST /register`

```json
{
  "new_user_username": "your_username",
  "new_user_password": "your_password",
  "username": "admin_username",
  "password": "admin_password"
}
```

### Login

`POST /login`

```json
{
  "username": "your_username",
  "password": "your_password"
}
```

The login response includes `user_settings_id`, which is used by the frontend to bind ComfyUI requests to the authenticated account.

## Notes

- Ordinary users only see assets generated or uploaded under their own account.
- Administrators can view all users' assets and legacy public assets.
- Existing public assets are not migrated automatically.
- A task running on a worker that stops heartbeating is marked
  `worker_lost`; it is never submitted again automatically.
- This extension improves access isolation for shared ComfyUI installs, but it is not a substitute for a full security review of your deployment.

## Bulk Registration

`admin/bulk_register_sentinel.py` preserves the existing form-encoded
`POST /register` contract and reads credentials from environment variables:

```bash
export COMFYUI_ADMIN_USER='admin-user'
export COMFYUI_ADMIN_PASS='admin-password'
python admin/bulk_register_sentinel.py
```

Optional variables include `COMFYUI_BASE_URL`, `COMFYUI_USERS_CSV`,
`COMFYUI_REGISTER_RESULTS`, `COMFYUI_REGISTER_TIMEOUT`, and
`COMFYUI_VERIFY_SSL`.

## 资源与连接监控

可选监控默认关闭；启用后沿用现有管理员后台的“资源与连接监控”入口，区分 TCP、WebSocket、浏览器页面和 JSON 工作流。
详见 [开发与配置](docs/资源与连接监控.md)、[排查手册](docs/连接异常排查手册.md)、
[每日维护与回滚](docs/每日维护与异常恢复.md)、[迁移检查清单](docs/服务器迁移检查清单.md)。
- [220 资源监控部署记录](docs/资源监控部署220.md)
