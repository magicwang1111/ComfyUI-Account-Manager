import asyncio
import csv
import importlib.util
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from contextlib import closing
from unittest.mock import Mock
from aiohttp import web

ROOT = Path(__file__).resolve().parents[1]

def load_module(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / file)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

ref = load_module('reference_archive', 'utils/reference_archive.py')
report = load_module('export_oss_task_summary', 'admin/export_oss_task_summary.py')
PNG = b'\x89PNG\r\n\x1a\n' + bytes(20)
MP4 = b'\x00\x00\x00\x18ftypisom' + bytes(50)

class ReferenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.archive = ref.ReferenceArchive(self.root / 'private', 0)
        self.context = NS(prompt_id='job', node_id='3', list_index=0)
        self.backend = Mock()
        self.worker = ref.ReferenceUploader(self.archive, NS(backend=self.backend,
            config=NS(prefix='test',server_id='220',bucket='test')))

    def sql(self, query):
        with closing(sqlite3.connect(self.archive.database)) as db, db:
            return db.execute(query).fetchall()

    def test_cleanup_retry_dedup_and_permissions(self):
        local = self.root / 'input.mp4'
        local.write_bytes(MP4)
        self.archive.save(self.context, local)
        local.unlink()
        self.archive.save(self.context, MP4)
        self.archive.save(self.context, b'RIFF1234WAVE')
        name, = self.sql('SELECT name FROM refs')[0]
        path = self.archive.root / name[:2] / name
        self.backend.upload_file.side_effect = [TimeoutError(), {}]
        self.assertTrue(self.worker.process())
        self.assertFalse(self.worker.process())
        self.assertEqual(path.read_bytes(), MP4)
        with self.assertRaises(web.HTTPServiceUnavailable):
            self.worker.signed(name)
        self.sql('UPDATE objects SET due=0')
        self.assertTrue(self.worker.process())
        self.assertTrue(self.backend.upload_file.call_args.kwargs['private'])
        self.assertIn('/private/references/220/', self.backend.upload_file.call_args.args[0])
        self.assertFalse(path.exists())
        self.context.prompt_id = 'another'
        self.archive.save(self.context, MP4)
        self.assertFalse(self.worker.process())
        self.assertEqual(len(self.sql('SELECT name FROM refs')), 2)
        self.backend.client.presign.return_value.url = 'https://oss.example/signed'
        with self.assertRaises(web.HTTPNotFound):
            self.worker.signed('missing')
        req = Mock()
        req.get.return_value = 'admin'
        req.__getitem__ = Mock(return_value='admin')
        req.match_info = {'name':name}
        with self.assertRaises(web.HTTPForbidden):
            asyncio.run(self.worker.handler(lambda _: False)(req))
        response = asyncio.run(self.worker.handler(lambda _: True)(req))
        self.assertEqual(response.status,302)
        self.assertEqual(response.headers['Location'],'https://oss.example/signed')

    def test_custom_save_and_kling_version(self):
        graph = {'1': {'class_type':'ComfyUI-Seedream 5.0 Flash','inputs':{'size':'2K'}},
                 '2': {'class_type':'ComfyUI-Seedream Save Image','inputs':{'images':['1',0]}},
                 '3': {'class_type':'Comfyui-Kling-Wrapper Image2Video','inputs':{'model':'kling-v3'}}}
        self.assertEqual(report.model_node(graph,'2'),'1')
        self.assertEqual(report.settings(graph,'1',{})[-1],'2K')
        self.assertEqual(report.settings(graph,'3',{})[0],'Kling 3.0')

    def test_report_integration(self):
        self.archive.save(self.context, MP4)
        self.archive.save(self.context, PNG)
        self.context.node_id = '7'
        self.archive.save(self.context, PNG + b'other')
        (self.root / 'reference_archive.json').write_text(json.dumps({'root':str(self.archive.root),
            'base_url':'http://internal'}),encoding='utf8')
        graph = {k:{'class_type':n,'inputs':i} for k,n,i in [
            ('1','Video Preprocess Preview',{}),
            ('3','Wan 3.0 API Reference To Video',dict(model_version='3.0-prime',duration=10,resolution='720P',reference_video_1=['1',0])),
            ('4','Wan 3.0 API Preview Video',dict(video_url=['3',0])),
            ('7','ComfyUI-Seedance Upload Asset',{}),
            ('8','ComfyUI-Seedance 2.5 Omni-to-Video',dict(model='doubao-seedance-2-5-flash-261115',asset_01=['7',0])),
            ('9','ComfyUI-Seedance Preview Video',dict(video_url=['8',0])),
            ('10','ComfyUI-LLM Timestamp Concat',dict(video_1=['4',0],video_2=['9',0]))]}
        path = self.root/'scheduler.sqlite3'
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript('CREATE TABLE scheduler_jobs(prompt_id,payload); CREATE TABLE scheduler_cloud_artifacts(id,ordinal,prompt_id,output_path,public_url,upload_status);')
            db.execute('INSERT INTO scheduler_jobs VALUES(?,?)',('job',json.dumps([1,'job',graph])))
            for k in ('1','4','9','10'):
                db.execute('INSERT INTO scheduler_cloud_artifacts VALUES(?,?,?,?,?,?)',(int(k),int(k),'job','outputs/'+k+'/images/0','https://oss/'+k+'.mp4','uploaded'))
        rows = report.detailed_rows(path,[dict(task_id='job', username='test',task_time='',task_result='生成状态：成功\nOSS链接：缺失')])
        self.assertEqual(len(rows),3)
        self.assertEqual(rows[0]['model'],'Wan 3.0 Prime')
        self.assertEqual(rows[0]['resolution'],'720p')
        self.assertEqual(rows[0]['duration'],10)
        self.assertEqual(rows[0]['input_assets'].count('http://internal/'),2)
        self.assertEqual(rows[1]['model'],'Seedance 2.5 Flash')
        self.assertEqual(rows[1]['input_assets'].count('http://internal/'),1)
        self.assertEqual(rows[2]['input_assets'],'视频1：https://oss/4.mp4\n视频2：https://oss/9.mp4')
        report.write_csv(self.root/'out.csv',rows)
        with (self.root/'out.csv').open(encoding='utf-8-sig',newline='') as handle:
            self.assertEqual([len(row) for row in csv.reader(handle)],[9]*4)
