import asyncio
import json
import os
from pathlib import Path
import struct
import tempfile
import unittest

from deploy import pool_media as media


class PoolMedia(unittest.IsolatedAsyncioTestCase):
    def test_never_publish_continuation_files(self):
        name = 'e' * 64 + '.ret'
        self.assertEqual(media.parts(name, private=('ret','memo')), [name])
        with self.assertRaises(ValueError): media.parts(name)
        with self.assertRaises(ValueError): media.parts(name, private=('req',))
        with self.assertRaises(ValueError): media.parts('../'+name, private=('ret',))
        with self.assertRaises(ValueError): media.parts('a.png', private=('ret',))

    def test_only_referenced_inputs(self):
        graph = {'1': dict(class_type='LoadImage', inputs={'image': 'first.png'}),
                 '2': dict(class_type='LoadVideo', inputs={'file': 'refs/a.mp4'}),
                 '3': dict(class_type='MediaInput.Files', inputs={'manifest': json.dumps(dict(
                     items=[dict(file='first.png'), dict(file='music.wav'), dict(file='')]))})}
        self.assertEqual(media.inputs(graph, Path('.')), [('input', n) for n in ('first.png', 'music.wav', 'refs/a.mp4')])

    def test_paths_and_preview(self):
        for name in ['../a.png', '/a.png', 'a//b.mp4', 'a\\b.png', ' .png', 'foo.py', 'a.png/.x.jpg']:
            with self.assertRaises(ValueError):
                media.parts(name)
        data = {'a': {'images': [dict(type='temp', filename='test.png', subfolder='')]},
                'b': {'video_url': ['/api/view?type=output&subfolder=video_xyz&filename=v.mp4']},
                'c': {'text': ['sample']}, 'd': dict(type='input', filename='test.png')}
        first = media.published(data, 'first')
        self.assertEqual(first['a']['images'][0]['subfolder'], 'first')
        self.assertIn('subfolder=first%2Fvideo_xyz', first['b']['video_url'][0])
        self.assertEqual(first['c'], data['c'])
        self.assertEqual(first['d'], data['d'])
        self.assertEqual(data['a']['images'][0]['subfolder'], '')

    @unittest.skipUnless(os.name == 'posix', 'Linux file descriptors')
    async def test_transfer(self):
        def content(rows, body):
            reader = asyncio.StreamReader()
            header = json.dumps([{'id': 1}, rows]).encode()
            reader.feed_data(struct.pack('!I', len(header)) + header + body)
            reader.feed_eof()
            return reader
        with tempfile.TemporaryDirectory() as base:
            root = Path(base)
            (root/'output').mkdir()
            rows = [['output', 'folder/a.png', 4]]
            for job, data in [('a', b'aaaa'), ('b', b'bbbb'), ('b', b'bbbb')]:
                result = await media.receive(content(rows, data), root, ('output', 'temp'), prefix=[job])
                self.assertEqual(result, {'id': 1})
            self.assertEqual((root/'output/a/folder/a.png').read_bytes(), b'aaaa')
            self.assertEqual((root/'output/b/folder/a.png').read_bytes(), b'bbbb')
            with self.assertRaises(asyncio.IncompleteReadError):
                await media.receive(content(rows, b'cc'), root, ('output',), prefix=['a'])
            self.assertEqual((root/'output/a/folder/a.png').read_bytes(), b'aaaa')
            for row in [['input', 'a.png', 4], ['output', '../a.mp4', 4], ['output', 'a.mp4', 257 << 20]]:
                with self.assertRaises(ValueError):
                    await media.receive(content([row], b'dddd'), root, ('output',), prefix=['a'])
            (root/'output/c').symlink_to(root/'output/a')
            with self.assertRaises(OSError):
                await media.receive(content(rows, b'eeee'), root, ('output',), prefix=['c'])
            os.link(root/'output/a/folder/a.png', root/'output/other.png')
            with self.assertRaises(ValueError):
                media.manifest(root, [('output','other.png')])
            self.assertEqual(media.manifest(root, [('output','b/folder/a.png')]), [['output','b/folder/a.png',4]])


def test_linked_selectors(tmp_path,monkeypatch):
    from contextlib import contextmanager
    @contextmanager
    def folder(root,parts):
        assert parts==['images']
        yield root/'images'
    monkeypatch.setattr(media.media,'directory',folder)
    (tmp_path/'images').mkdir()
    for name in ['a.png','b.png','c.png']:
        (tmp_path/'images'/name).touch()
    graph={'1':dict(class_type='CR Text',inputs=dict(text='images')),
           '2':dict(class_type='CR Text',inputs=dict(text='[ab]*.png')),
           '3':dict(class_type='Load Image Batch',inputs=dict(folder=['1',0],pattern=['2',0])),
           '4':dict(class_type='CR Text',inputs=dict(text=json.dumps({'items':[{'file':'other.wav'}]}))),
           '5':dict(class_type='MediaInput.Files',inputs=dict(manifest=['4',0]))}
    assert media.inputs(graph,tmp_path)==[('input','images/a.png'),('input','images/b.png'),('input','other.wav')]
