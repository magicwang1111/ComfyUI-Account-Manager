import json
import sqlite3
from types import SimpleNamespace
from pathlib import Path

import pytest
from tools import isolated_preflight as check


def test_policy_check_is_read_only(tmp_path):
    db = tmp_path / 'test.db'
    with pytest.raises(sqlite3.Error):
        check.check_policy(db)
    assert not db.exists()
    conn = sqlite3.connect(db)
    conn.execute('create table policy(uid text,body text)')
    conn.execute("insert into policy values('',?)", (json.dumps(dict(strict_access=True, self_enroll=False,
                 mfa='all', mode='enforce', devices=True, reject_legacy=True)),))
    conn.commit()
    check.check_policy(db)
    conn.execute("update policy set body='{}'")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match='strict_policy'):
        check.check_policy(db)


def test_deny_root(monkeypatch, tmp_path):
    monkeypatch.setattr(check.sys, 'platform', 'linux')
    monkeypatch.setattr(check.os, 'geteuid', lambda: 0, raising=False)
    with pytest.raises(ValueError, match='non_root'):
        check.check(tmp_path)


def test_reject_credentials_inside_plugin(tmp_path):
    with pytest.raises(ValueError, match='external_credentials'):
        check.check_credentials(tmp_path / 'keys', tmp_path)


def test_readonly_files(tmp_path, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(check.os, 'access', lambda p, mode: mode == check.os.R_OK)
        m.setattr(Path, 'lstat', lambda p: SimpleNamespace(st_mode=0o100400, st_size=44))
        check.check_credentials(tmp_path, tmp_path / 'plugin')
        m.setattr(Path, 'lstat', lambda p: SimpleNamespace(st_mode=0o100444, st_size=44))
        with pytest.raises(ValueError, match='permissions'):
            check.check_credentials(tmp_path, tmp_path / 'plugin')


def test_isolated_example_matches_runtime():
    root = Path(__file__).resolve().parents[1] / 'examples/isolated'
    config = json.loads((root / 'config.json').read_text())
    assert config['separate_users'] and config['manager_admin_only']
    assert not config['distributed_queue_enabled'] and not config['cloud_archive_enabled']
    unit = (root / 'comfy-image.service').read_text()
    for key in ('secret_key.txt', 'totp.key', 'gateway.key', 'scheduler_secret.txt', 'admin_bridge.key'):
        assert f'LoadCredential={key}:/etc/comfy-image/{key}' in unit
    assert 'PrivateNetwork=yes' in unit and 'User=comfy-image' in unit
    assert 'ProtectSystem=strict' in unit and 'NoNewPrivileges=yes' in unit
    assert 'isolated_preflight.py' in unit and '--listen 127.0.0.1' in unit
    assert '--disable-all-custom-nodes --whitelist-custom-nodes ComfyUI-Account-Manager ' in unit
