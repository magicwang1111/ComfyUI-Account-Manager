import runpy
import shutil
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from monitor.security import Store
from monitor.security.relay import cipher


@pytest.fixture
def config(tmp_path, monkeypatch):
    config = tmp_path / 'plugin/utils/config.py'
    config.parent.mkdir(parents=True)
    shutil.copyfile(Path(__file__).parents[1] / 'utils/config.py', config)
    monkeypatch.delenv('SECRET_KEY', raising=False)
    monkeypatch.delenv('AM_CREDENTIALS_DIRECTORY', raising=False)
    return config


def test_mounted_credentials(config, tmp_path, monkeypatch):
    keys = tmp_path / 'credentials'
    keys.mkdir()
    monkeypatch.setenv('AM_CREDENTIALS_DIRECTORY', str(keys))
    monkeypatch.setenv('SECRET_KEY', 'unused')
    store = Store(tmp_path / 'plugin/users.json')
    with pytest.raises(FileNotFoundError):
        runpy.run_path(str(config))
    with pytest.raises(FileNotFoundError):
        store.provision()
    assert not list(keys.iterdir())
    (keys / 'secret_key.txt').write_text('short')
    with pytest.raises(ValueError):
        runpy.run_path(str(config))
    (keys / 'secret_key.txt').write_text('x' * 64)
    (keys / 'totp.key').write_bytes(Fernet.generate_key())
    (keys / 'gateway.key').write_bytes(Fernet.generate_key())
    assert runpy.run_path(str(config))['SECRET_KEY'] == 'x' * 64
    store.provision()
    assert store.open_secret('sample', store.seal('sample', 'fixture')) == 'fixture'
    assert cipher(store)
    assert not (tmp_path / 'plugin/secret_key.txt').exists()


@pytest.mark.parametrize('value', ['', 'relative'])
def test_no_implicit_fallback(config, tmp_path, monkeypatch, value):
    monkeypatch.setenv('AM_CREDENTIALS_DIRECTORY', value)
    with pytest.raises(ValueError):
        runpy.run_path(str(config))
    with pytest.raises(ValueError):
        Store(tmp_path / 'plugin/users.json').provision()


def test_local_persistence(config):
    with pytest.warns(UserWarning):
        first = runpy.run_path(str(config))
    assert runpy.run_path(str(config))['SECRET_KEY'] == first['SECRET_KEY']


def test_scheduler_and_admin_do_not_create_local_keys(tmp_path, monkeypatch):
    from test_internal_api import InternalSigner
    from monitor.admin_bridge import AdminBridge
    from test_port_upload import policy, leases
    keys = tmp_path / 'keys'
    keys.mkdir()
    monkeypatch.setenv('AM_CREDENTIALS_DIRECTORY', str(keys))
    old = tmp_path / 'old.txt'
    with pytest.raises(FileNotFoundError):
        InternalSigner(old)
    (keys / 'scheduler_secret.txt').write_bytes(b'x' * 64)
    assert InternalSigner(old).secret_file.parent == keys
    assert not old.exists()
    policy.PortPolicy(leases.PortLeases(tmp_path / 'ports.db'), 8180, None, None).initialize_bridge()
    assert not (tmp_path / 'admin_bridge.key').exists()
    assert AdminBridge(old, []).key_path == keys / 'admin_bridge.key'


def test_isolated_init_requires_invite_and_preserves_existing_policy(tmp_path, monkeypatch):
    from tools.mfa_console import initialize_isolated
    from test_mfa import challenge
    store = Store(tmp_path / 'accounts.json')
    keys = tmp_path / 'credentials'
    keys.mkdir()
    (keys / 'totp.key').write_bytes(Fernet.generate_key())
    monkeypatch.setenv('AM_CREDENTIALS_DIRECTORY', str(keys))
    initialize_isolated(store)
    initialize_isolated(store)
    assert challenge(store)['stage'] == 'invite'
    assert store.current()['strict_access'] and store.current()['reject_legacy']
    with store.db(True) as db:
        db.execute("UPDATE policy SET body='{}'")
    with pytest.raises(ValueError, match='empty'):
        initialize_isolated(store)
    assert not store.current()['strict_access']
