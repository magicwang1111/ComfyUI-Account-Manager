"""Offline Linux ExecStartPre for the restricted image service. Never loads the plugin."""
import json
import os
import sqlite3
import stat
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def check_policy(db):
    with closing(sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        row = conn.execute("SELECT body FROM policy WHERE uid='' ").fetchone()
        settings = json.loads(row[0]) if row else {}
        required = dict(strict_access=True, self_enroll=False, mfa='all', mode='enforce',
                        devices=True, reject_legacy=True)
        if any(settings.get(k) != v for k, v in required.items()):
            raise ValueError('strict_policy_required')


def check_credentials(directory, plugin):
    if not directory.is_absolute() or directory.resolve().is_relative_to(plugin.resolve()):
        raise ValueError('external_credentials_required')
    if not directory.is_dir() or directory.is_symlink() or os.access(directory, os.W_OK):
        raise ValueError('readonly_directory_required')
    for name in ('secret_key.txt', 'totp.key', 'gateway.key', 'scheduler_secret.txt', 'admin_bridge.key'):
        path = directory / name
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or not os.access(path, os.R_OK)
                or os.access(path, os.W_OK) or info.st_size < 32):
            raise ValueError('invalid_credential_permissions_or_size')


def check(plugin):
    if sys.platform != 'linux' or os.geteuid() == 0:
        raise ValueError('non_root_linux_service_required')
    check_credentials(Path(os.environ.get('AM_CREDENTIALS_DIRECTORY', '')), plugin)
    config = json.loads((plugin / 'config.json').read_text(encoding='utf-8'))
    if config.get('separate_users', config.get('seperate_users')) is not True:
        raise ValueError('separate_users_required')
    if config.get('manager_admin_only') is not True:
        raise ValueError('manager_admin_only_required')
    users = (plugin / config.get('users_db', 'users_db.json')).resolve()
    if not users.is_file() or users.is_relative_to(plugin.resolve()):
        raise ValueError('external_users_required')
    if any(os.access(plugin / name, os.W_OK) for name in ('.', 'config.json', 'account_manager.py', 'utils')):
        raise ValueError('readonly_plugin_required')
    check_policy(users.parent / 'security-data/security.sqlite3')


if __name__ == '__main__':
    try:
        check(ROOT)
    except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError) as exc:
        code = str(exc) if type(exc) is ValueError and str(exc).replace('_', '').isalpha() else type(exc).__name__
        sys.exit('Isolated service check failed: ' + code)
    print('Isolated service prerequisites checked')
