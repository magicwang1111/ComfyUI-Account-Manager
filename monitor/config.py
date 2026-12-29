"""Explicit, standalone configuration; never imports the plugin config."""
import argparse
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@dataclass
class Config:
    scheduler: Path
    users: Path
    database: Path
    host: str = '127.0.0.1'
    port: int = 8191
    ports: list = field(default_factory=lambda: list(range(8180, 8188)))
    interval: float = 5
    heartbeat_timeout: float = 60
    disk_paths: list = field(default_factory=list)
    queue_warn_seconds: float = 600
    running_warn_seconds: float = 1800
    memory_warn_percent: float = 10
    disk_warn_gb: float = 15
    minute_days: int = 30
    hour_days: int = 365
    timezone: str = 'Asia/Shanghai'
    session_hours: float = 8
    public_origin: str = ''
    tls_cert: str = ''
    tls_key: str = ''
    allow_insecure_http: bool = False
    demo: bool = False
    batch_size: int = 200
    connection_dir: Path = None
    upload_dir: Path = None
    admin_bridge_key: Path = None
    history: Path = None

    def validate(self):
        self.scheduler = Path(self.scheduler).resolve()
        self.users = Path(self.users).resolve()
        self.database = Path(self.database).resolve()
        self.history = Path(self.history).resolve() if self.history else self.scheduler.with_name('history.sqlite3')
        protected = [self.scheduler, self.users, self.history]
        # Include hard links and SQLite sidecar names, not just path spelling.
        for source in protected:
            if self.database == source or (self.database.exists() and source.exists()
                                           and self.database.samefile(source)):
                raise ValueError('监控库不能与调度库或账号文件相同')
        for source in (self.scheduler, self.history):
            for suffix in ('-wal', '-shm', '-journal'):
                sidecar = Path(str(source) + suffix)
                if self.database == sidecar or (self.database.exists() and sidecar.exists()
                                                and self.database.samefile(sidecar)):
                    raise ValueError('监控库不能覆盖来源库附属文件')
        if not 1 <= self.port <= 65535 or not self.ports or len(set(self.ports)) != len(self.ports):
            raise ValueError('端口配置无效')
        if any(not 1 <= p <= 65535 for p in self.ports):
            raise ValueError('实例端口无效')
        if not 1 <= self.interval <= 300 or self.session_hours <= 0:
            raise ValueError('采样周期须为 1–300 秒，会话有效期须为正数')
        if min(self.minute_days, self.hour_days, self.batch_size) < 1:
            raise ValueError('保留周期和同步批量须为正数')
        if self.hour_days < self.minute_days:
            raise ValueError('小时保留周期不能短于分钟保留周期')
        if min(self.queue_warn_seconds, self.running_warn_seconds, self.disk_warn_gb) < 0:
            raise ValueError('告警阈值不能为负数')
        if not 0 <= self.memory_warn_percent <= 100:
            raise ValueError('内存告警阈值应为可用百分比')
        self.heartbeat_timeout = max(self.interval * 2, self.heartbeat_timeout)
        self.disk_paths = [Path(p).resolve() for p in (self.disk_paths or [self.database.parent])]
        try:
            ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError('时区数据不可用，请安装 tzdata') from exc
        from .ingress import current
        cfg = current()
        if cfg and not (self.port == cfg.admin and self.host == cfg.host and self.tls_cert and not self.public_origin):
            if (self.port != 8191 or self.host != '127.0.0.1' or self.public_origin != cfg.origin(8191)
                    or self.allow_insecure_http or self.tls_cert):
                raise ValueError('220 requires a loopback monitor and its configured HTTPS origin')
        local = self.host in ('127.0.0.1', 'localhost', '::1')
        if bool(self.tls_cert) != bool(self.tls_key):
            raise ValueError('TLS 证书与私钥须同时配置')
        if not local and not self.tls_cert and not self.allow_insecure_http:
            raise ValueError('非回环监听必须配置 TLS；推荐回环监听配合 HTTPS 代理或 SSH 隧道')
        if self.public_origin:
            parts = urlsplit(self.public_origin)
            if (parts.scheme != 'https' or not parts.hostname or parts.path or parts.query
                    or parts.fragment or parts.username or parts.password):
                raise ValueError('public-origin 必须是无路径的 HTTPS 来源')
        return self

    @property
    def origin(self):
        host = f'[{self.host}]' if ':' in self.host else self.host
        return self.public_origin or f'{"https" if self.tls_cert else "http"}://{host}:{self.port}'

    @property
    def secure_cookie(self):
        return self.origin.startswith('https://')


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description='Account Manager 独立管理员只读监控')
    for name, help_text in [('scheduler', '共享 scheduler.sqlite3 路径'),
                            ('users', '现有 users_db.json 路径'),
                            ('database', '独立 monitor.sqlite3 路径')]:
        parser.add_argument('--' + name, type=Path, required=True, help=help_text)
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--history', type=Path, help='只读共享历史，默认调度库同级 history.sqlite3')
    parser.add_argument('--connection-dir', type=Path, help='插件连接快照目录（默认调度库同级 resource-monitor）')
    parser.add_argument('--upload-dir', type=Path, help='上传监控只读来源，默认调度库同级 upload-monitor')
    parser.add_argument('--admin-bridge-key', type=Path, help='只读管理委派密钥，默认调度库同级 admin_bridge.key')
    parser.add_argument('--port', type=int, default=8191)
    parser.add_argument('--ports', default='8180,8181,8182,8183,8184,8185,8186,8187')
    parser.add_argument('--disk-path', type=Path, action='append', dest='disk_paths')
    for name, default in [('interval', 5), ('heartbeat-timeout', 60), ('queue-warn-seconds', 600),
                          ('running-warn-seconds', 1800), ('memory-warn-percent', 10),
                          ('disk-warn-gb', 15), ('session-hours', 8)]:
        parser.add_argument('--' + name, type=float, default=default)
    for name, default in [('minute-days', 30), ('hour-days', 365), ('batch-size', 200)]:
        parser.add_argument('--' + name, type=int, default=default)
    parser.add_argument('--timezone', default='Asia/Shanghai')
    parser.add_argument('--public-origin', default='')
    parser.add_argument('--tls-cert', default='')
    parser.add_argument('--tls-key', default='')
    parser.add_argument('--allow-insecure-http', action='store_true',
                        help='显式允许内网 HTTP 直接访问；密码与会话未经传输加密')
    parser.add_argument('--demo', action='store_true', help='页面明确标示合成演示数据')
    args = vars(parser.parse_args(argv))
    try:
        args['ports'] = [int(p) for p in args['ports'].split(',')]
        return Config(**args).validate()
    except ValueError as exc:
        parser.error(str(exc))
