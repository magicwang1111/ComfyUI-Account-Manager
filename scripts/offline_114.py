"""Run the selected synthetic tests without inherited credentials or outbound Python sockets."""
import ipaddress
import os
import json
from pathlib import Path
import sys


def guard(event, args):
    if event in ('socket.connect', 'socket.sendto', 'socket.getaddrinfo', 'socket.gethostbyname'):
        address = args[0] if event.startswith('socket.get') else args[1]
        host = address[0] if isinstance(address, tuple) else address
        if host == 'localhost' or ipaddress.ip_address(host).is_loopback:
            return
        raise PermissionError('Offline regression')
    if event == 'subprocess.Popen' and args and os.getenv('AM114_TEST_GIT') == '1':
        exe, command, cwd, env = args
        allowed = (['init'], ['add','deploy'],
                   ['-c','user.name=Test','-c','user.email=test@example.invalid','commit','-m','test'])
        archive = command[1:4] == ['archive','HEAD','--'] and all(
            name.startswith('deploy/') and name.endswith('.py') and '..' not in name for name in command[4:])
        if (exe == 'git' and cwd and Path(cwd).resolve().is_relative_to(Path(os.environ['HOME']))
                and env is None and (command[1:] in allowed or archive)):
            return
    if event in ('subprocess.Popen', 'os.system', 'os.exec', 'os.posix_spawn'):
        raise PermissionError('Offline regression')


class Results:
    def __init__(self):
        self.stats = dict(passed_cases=[], skipped=[], failed=[], failure_messages={})

    def pytest_runtest_logreport(self, report):
        if report.failed or report.skipped or report.when == 'call':
            key = 'failed' if report.failed else 'skipped' if report.skipped else 'passed_cases'
            self.stats[key].append(report.nodeid)
            if report.failed and report.when == 'call':
                self.stats['failure_messages'][report.nodeid] = report.longrepr.reprcrash.message[:300]


if __name__ == '__main__':
    sys.addaudithook(guard)
    import pytest
    sys.path.insert(0, str(Path.cwd()))
    results = Results()
    status = pytest.main(['-p','pytest_asyncio.plugin','--rootdir=tests','--confcutdir=tests',
                          '-o','asyncio_default_fixture_loop_scope=function','-q','--tb=short','-rs',*sys.argv[2:]], plugins=[results])
    Path(sys.argv[1]).write_text(json.dumps(results.stats))
    sys.exit(status)
