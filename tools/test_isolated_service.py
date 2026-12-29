"""Run offline security regression tests from a standalone worktree."""
import argparse
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
SUITES = '''workflow_policy isolated_preflight workflow_inventory mounted_credentials
web_grants security_http security mfa api_keys https_gateway internal_api
monitor_administration scheduler_store direct_http port_upload asset_access
asset_api_isolation history_store history_assets api_applications'''.split()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--comfy', type=Path, default=ROOT.parents[1])
    args = parser.parse_args()
    core = args.comfy.resolve()
    if not (core / 'utils/mime_types.py').is_file() or not (core / 'nodes.py').is_file():
        parser.error('Pass the ComfyUI checkout with --comfy')
    # Both trees contain modules named utils and nodes. Core must come first.
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, (core, ROOT))))
    for name in ('AM_CREDENTIALS_DIRECTORY', 'SECRET_KEY', 'ACCOUNT_MANAGER_INSTANCE_PORT'):
        env.pop(name, None)
    cmd = [sys.executable, '-m', 'pytest', '--confcutdir=.', '-q', '--tb=short']
    cmd.extend(f'test_{suite}.py' for suite in SUITES)
    raise SystemExit(subprocess.call(cmd, cwd=ROOT / 'tests', env=env))
