"""Independent boundary regressions found during monitor code review."""

import json
import os
import secrets
from concurrent.futures import ThreadPoolExecutor

import bcrypt
import pytest

from monitor.auth import Auth, AuthError, read_accounts
from monitor.config import Config
from monitor.locking import MonitorLock


def test_sqlite_sidecar_hardlink_is_never_monitor_target(tmp_path):
    source = tmp_path / 'source.sqlite3'
    users = tmp_path / 'accounts.json'
    source.write_bytes(b'not-opened')
    users.write_text('{}')
    for suffix in ('-wal', '-shm', '-journal'):
        sidecar = tmp_path / ('source.sqlite3' + suffix)
        sidecar.write_bytes(b'protected')
        alias = tmp_path / ('alias' + suffix)
        try:
            os.link(sidecar, alias)
        except OSError:
            pytest.skip('filesystem does not support hard links')
        with pytest.raises(ValueError):
            Config(source, users, alias).validate()
        assert sidecar.read_bytes() == b'protected'


def test_process_lock_prevents_source_hardlink_alias(tmp_path):
    source = tmp_path / 'source.sqlite3'
    alias = tmp_path / 'same-source.sqlite3'
    source.write_bytes(b'protected')
    try:
        os.link(source, alias)
    except OSError:
        pytest.skip('filesystem does not support hard links')
    with MonitorLock(source, tmp_path / 'first.db'):
        with pytest.raises(RuntimeError):
            with MonitorLock(alias, tmp_path / 'second.db'):
                pass
    assert source.read_bytes() == b'protected'


def test_lock_remains_exclusive_when_target_created_after_acquire(tmp_path):
    source, target = tmp_path / 'source.db', tmp_path / 'monitor.db'
    source.write_bytes(b'source')
    with MonitorLock(source, target):
        target.write_bytes(b'created-after-lock')
        with pytest.raises(RuntimeError):
            with MonitorLock(source, target):
                pass
        other_source = tmp_path / 'other-source.db'
        other_source.write_bytes(b'other-source')
        with pytest.raises(RuntimeError):
            with MonitorLock(other_source, target):
                pass


def test_concurrent_logins_cannot_bypass_account_rate_limit(tmp_path):
    password = secrets.token_urlsafe(24)
    path = tmp_path / 'accounts.json'
    path.write_text(json.dumps({'a': {'username': 'admin', 'admin': True,
        'password': bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=4)).decode()}}))
    auth = Auth(path)
    def attempt(number):
        try:
            auth.login('admin', 'wrong-password', 'synthetic-ip-' + str(number))
        except AuthError as error:
            return error.status
    with ThreadPoolExecutor(max_workers=12) as executor:
        outcomes = list(executor.map(attempt, range(12)))
    assert outcomes.count(401) == 5
    assert outcomes.count(429) == 7


def test_accounts_are_only_read_and_malformed_file_fails_closed(tmp_path):
    path = tmp_path / 'accounts.json'
    value = {'a': {'username': '<script>alert(1)</script>', 'admin': True,
                   'password': '$2b$04$synthetic-hash'}}
    original = json.dumps(value).encode()
    path.write_bytes(original)
    records = read_accounts(path)
    assert 'password' not in records['a']
    assert path.read_bytes() == original
    path.write_text('{broken')
    with pytest.raises(AuthError) as error:
        read_accounts(path)
    assert error.value.status == 503
    assert path.read_text() == '{broken'


def test_invalid_retention_rejected_before_service_initialization(tmp_path):
    with pytest.raises(ValueError):
        Config(tmp_path/'source', tmp_path/'users', tmp_path/'monitor', minute_days=30, hour_days=1).validate()


@pytest.mark.parametrize('malformed_admin', ['false', 'true', 1, [], {}])
def test_malformed_admin_flag_does_not_grant_monitor_access(tmp_path, malformed_admin):
    path = tmp_path / 'accounts.json'
    path.write_text(json.dumps({'a': {'username':'test', 'password':'test', 'admin':malformed_admin}}))
    with pytest.raises(AuthError) as error:
        read_accounts(path)
    assert error.value.status == 503
