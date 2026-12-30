import base64
import importlib.util
import json
from pathlib import Path
import subprocess
import zlib

import pytest

spec = importlib.util.spec_from_file_location('stage',Path(__file__).parents[1]/'deploy/stage_114_pool.py')
stage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stage)


def test_native_archive_ignores_dirty_tree(tmp_path,monkeypatch):
    monkeypatch.setattr(stage,'ROOT',tmp_path)
    def git(*args):
        subprocess.run(['git',*args],cwd=tmp_path,check=True)
    git('init')
    (tmp_path/'deploy').mkdir()
    for path in stage.NATIVE:
        (tmp_path/path).write_text('original = True\n')
    git('add','deploy')
    git('-c','user.name=Test','-c','user.email=test@example.invalid','commit','-m','test')
    (tmp_path/'deploy/pool_worker.py').write_text('dirty = True')
    src = json.loads(zlib.decompress(base64.b64decode(stage.package('HEAD',native=True))))
    assert src==dict.fromkeys(stage.NATIVE,'original = True\n')


def test_remote_tip(monkeypatch):
    monkeypatch.setattr(stage.subprocess,'check_output',lambda *a,**k:'a'*40+'\trefs/heads/main\n')
    stage.require_main('a'*40)
    with pytest.raises(ValueError):
        stage.require_main('b'*40)


def test_upload_release_members():
    # Both the editor refresh notice and its worker-side media dependency must ship.
    required = {'monitor/static/business/migrate.js', 'monitor/canvas_114.py',
                'deploy/business_nodes.py', 'deploy/native_media.py', 'deploy/provider_wire.py'}
    assert required <= set(stage.FILES + stage.PORTAL)
    assert all((stage.ROOT / name).is_file() for name in required)
