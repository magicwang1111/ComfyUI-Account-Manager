"""Linux worker identity, persisted across exec and checked before signalling."""
import json
import os
from pathlib import Path
import signal
import sys


def identity(pid):
    proc = Path('/proc')/str(pid)
    return [pid, (proc/'stat').read_text().rsplit(')', 1)[1].split()[19],
            Path('/proc/sys/kernel/random/boot_id').read_text().strip()]


def record(port):
    return Path(__file__).resolve().parents[1]/'logs'/'instances'/str(port)/'worker.json'


def stop(port, host, app, expected_pid=None, *, check_only=False):
    import psutil
    saved = json.loads(record(port).read_text())
    pid = saved[0]
    if expected_pid is not None and pid != expected_pid:
        raise RuntimeError('scheduler PID changed')
    fd = os.pidfd_open(pid)
    try:
        process = psutil.Process(pid)
        args = process.cmdline()
        sockets = [(c.pid, c.laddr.ip) for c in psutil.net_connections(kind='tcp')
                   if c.status == 'LISTEN' and c.laddr.port == int(port)]
        if (identity(pid) != saved or Path(process.cwd()).resolve() != Path(app).resolve()
                or args[1:2] != ['main.py'] or args.count('--port') != 1 or args.count('--listen') != 1
                or args[args.index('--port')+1] != str(port) or args[args.index('--listen')+1] != host
                or sockets != [(pid, host)]):
            raise RuntimeError('worker identity or listener mismatch')
        if not check_only:
            signal.pidfd_send_signal(fd, signal.SIGTERM)
    finally:
        os.close(fd)


if __name__ == '__main__':
    if sys.argv[1] == 'launch':
        path = record(int(os.environ['ACCOUNT_MANAGER_INSTANCE_PORT']))
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(f'.{os.getpid()}')
        temp.write_text(json.dumps(identity(os.getpid())))
        temp.replace(path)
        os.execvp(sys.argv[2], sys.argv[2:])
    elif sys.argv[1] in ('stop', 'check'):
        stop(*sys.argv[2:], check_only=sys.argv[1] == 'check')
    else:
        raise SystemExit('expected launch, check or stop')
