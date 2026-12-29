"""Offline Linux root tests with synthetic source and destination in a temporary tree."""
import contextlib
import importlib.util
import io
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch


@unittest.skipUnless(sys.platform == 'linux' and os.geteuid() == os.getegid() == 0, 'Linux root sandbox only')
class Provision(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location('tool', Path(__file__).resolve().parents[1] /
                                                      'deploy' / 'provision_114_providers.py')
        self.tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.tool)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root/'source'
        self.dest = self.root/'target'
        self.tool.SOURCE = str(self.source)
        self.tool.DESTINATION = str(self.dest)
        self.live = self.dest/'configs'
        self.paths = [Path(p)/n for p,names in self.tool.FILES.items() for n in names]
        self.assertEqual(len(self.paths), 15)
        for rel in self.paths:
            (self.source/rel).parent.mkdir(parents=True,exist_ok=True)
            (self.source/rel).write_bytes(b'{"example":"SYNTHETIC"}')
        self.first = self.source/self.paths[0]

    def test_install_rotate(self):
        (self.source/'unapproved.json').write_bytes(b'ignored')
        self.tool.provision('check',0)
        self.assertFalse(self.dest.exists())
        self.tool.provision('install',0)
        self.assertEqual({p.relative_to(self.live) for p in self.live.rglob('*.json')},set(self.paths))
        for p in self.live.rglob('*'):
            self.assertEqual(stat.S_IMODE(p.stat().st_mode),0o700 if p.is_dir() else 0o600)
            self.assertEqual((p.stat().st_uid,p.stat().st_gid),(0,0))
        self.first.write_bytes(b'{"example":2}')
        with self.assertRaises(ValueError):
            self.tool.provision('install',0)
        self.tool.provision('rotate',0)
        self.assertEqual(list(self.dest.iterdir()),[self.live])
        for rel in self.paths:
            self.assertEqual((self.source/rel).read_bytes(),(self.live/rel).read_bytes())

    def test_source_rejections(self):
        for kind in ['missing','empty','large','symlink','hardlink','fifo','writable']:
            self.first.unlink(missing_ok=True)
            other = self.source/self.paths[-1]
            if kind == 'empty': self.first.touch()
            if kind == 'large': self.first.write_bytes(b'.'*(self.tool.MAX_SIZE+1))
            if kind == 'symlink': self.first.symlink_to(other)
            if kind == 'hardlink': os.link(other,self.first)
            if kind == 'fifo': os.mkfifo(self.first)
            if kind == 'writable':
                self.first.write_bytes(b'example')
                self.first.chmod(0o666)
            with self.subTest(kind=kind),self.assertRaises((OSError,ValueError)):
                self.tool.provision('install',0)
            self.assertFalse(self.dest.exists())

    def test_linked_parent_and_target(self):
        linked = self.root/'linked'
        linked.symlink_to(self.source,target_is_directory=True)
        self.tool.SOURCE = str(linked)
        with self.assertRaises(OSError): self.tool.provision('install',0)
        self.tool.SOURCE = str(self.source)
        self.dest.symlink_to(self.source,target_is_directory=True)
        with self.assertRaises(OSError): self.tool.provision('install',0)
        self.dest.unlink()
        self.tool.provision('install',0)
        victim = self.live/self.paths[-1]
        victim.unlink()
        victim.symlink_to(self.first)
        with self.assertRaises(ValueError): self.tool.provision('rotate',0)
        self.assertTrue(victim.is_symlink())

    def test_failed_copy_keeps_previous_set(self):
        self.tool.provision('install',0)
        before = self.live.stat().st_ino
        self.first.write_bytes(b'example')
        with patch.object(os,'sendfile',side_effect=OSError('synthetic')),self.assertRaises(OSError):
            self.tool.provision('rotate',0)
        self.assertEqual(list(self.dest.iterdir()),[self.live])
        self.assertEqual(self.live.stat().st_ino,before)
        self.assertNotEqual(self.first.read_bytes(),(self.live/self.paths[0]).read_bytes())

    def test_no_content_printed(self):
        output = io.StringIO()
        old = os.umask(0o077)
        self.addCleanup(os.umask,old)
        with patch.object(self.tool.pwd,'getpwnam') as account,contextlib.redirect_stdout(output),contextlib.redirect_stderr(output):
            account.return_value.pw_uid = 0
            with patch.object(sys,'argv',['tool','--install']):
                self.assertEqual(self.tool.main(),0)
                self.assertEqual(self.tool.main(),1)
        self.assertNotIn('SYNTHETIC',output.getvalue())
        self.assertNotIn(str(self.root),output.getvalue())


if __name__ == '__main__':
    unittest.main()
