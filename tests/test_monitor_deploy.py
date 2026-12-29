"""Reject incomplete release packages before switching the running monitor."""
from pathlib import Path
import shutil

import pytest

from tools.deploy_monitor import validate_release_assets


@pytest.mark.parametrize('asset', ['administration.html', 'administration.js', 'administration.css'])
@pytest.mark.parametrize('empty', [False, True])
def test_reject_missing_or_empty_management_assets(tmp_path, asset, empty):
    import monitor
    root = Path(monitor.__file__).resolve().parent.parent
    shutil.copytree(root / 'monitor' / 'static', tmp_path / 'monitor' / 'static')
    target = tmp_path / 'account-manager-web'
    target.mkdir()
    for source in (root / 'account-manager-web').glob('administration.*'):
        shutil.copy2(source, target / source.name)
    validate_release_assets(tmp_path)
    if empty:
        (target / asset).write_bytes(b'')
    else:
        (target / asset).unlink()
    with pytest.raises(ValueError, match=asset):
        validate_release_assets(tmp_path)


def test_effective_database():
    from tools.deploy_monitor import effective_database
    origin = 'https://172.16.4.220:9191'
    cmd = ('{ path=/bin/python ; argv[]=/bin/python -m monitor --host 127.0.0.1 --port 8191 '
           '--database=/data/current.sqlite3 --public-origin '+origin+' ; ignore_errors=no ; }')
    assert effective_database(cmd, origin) == Path('/data/current.sqlite3')
    for bad in (cmd+cmd,cmd.replace('127.0.0.1','0.0.0.0'),cmd.replace('--database','--allow-insecure-http --database')):
        with pytest.raises(ValueError):
            effective_database(bad,origin)
