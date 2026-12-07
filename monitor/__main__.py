"""python -m monitor --help (no ComfyUI/Torch initialization)."""
import logging
import ssl

from aiohttp import web

from .api import create_app
from .config import parse_args
from .locking import MonitorLock


def main():
    config = parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    tls = None
    if config.tls_cert:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(config.tls_cert, config.tls_key)
    try:
        with MonitorLock(config.scheduler, config.database):
            web.run_app(create_app(config), host=config.host, port=config.port, ssl_context=tls,
                        access_log=None, shutdown_timeout=10)
    except (RuntimeError, OSError, ValueError) as exc:
        # No private path or raw source errors in routine logs.
        logging.error('监控启动失败 (%s)。检查配置、端口、权限及重复进程。', type(exc).__name__)
        raise SystemExit(1) from None


if __name__ == '__main__':
    main()
