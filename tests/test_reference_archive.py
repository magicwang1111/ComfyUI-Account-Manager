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
report = load_module('export_oss_task_details', 'admin/export_oss_task_details.py')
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
        self.archive.save(self.context, b'unsupported')
        name, = self.sql('SELECT name FROM refs')[0]
        path = self.archive.root / name[:2] / name
        self.backend.upload_file.side_effect = [TimeoutError(), {}]
        self.assertTrue(self.worker.process())
        self.assertFalse(self.worker.process())
        self.worker.cleanup_ready()
        self.assertEqual(path.read_bytes(), MP4)
        with self.assertRaises(web.HTTPServiceUnavailable):
            self.worker.signed(name)
        self.sql('UPDATE objects SET due=0')
        self.assertTrue(self.worker.process())
        self.assertTrue(self.backend.upload_file.call_args.kwargs['private'])
        self.assertIn('/private/references/220/', self.backend.upload_file.call_args.args[0])
        self.assertFalse(path.exists())
        path.write_bytes(MP4)  # interrupted unlink after the ready commit
        self.worker.cleanup_ready()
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
        self.assertEqual(rows[0]['input_assets'].count('待完成'),2)
        self.sql('UPDATE objects SET ready=1')
        rows = report.detailed_rows(path,[dict(task_id='job',username='test',task_time='',task_result='成功')])
        self.assertEqual(rows[0]['input_assets'].count('http://internal/'),2)
        self.assertEqual(rows[1]['model'],'Seedance 2.5 Flash')
        self.assertEqual(rows[1]['input_assets'].count('http://internal/'),1)
        self.assertEqual(rows[2]['input_assets'],'视频1：https://oss/4.mp4\n视频2：https://oss/9.mp4')
        report.write_csv(self.root/'out.csv',rows)
        with (self.root/'out.csv').open(encoding='utf-8-sig',newline='') as handle:
            self.assertEqual([len(row) for row in csv.reader(handle)],[9]*4)

    def test_input_upload_and_prompt_survive_cleanup(self):
        root = self.root/'input'
        root.mkdir()
        (root/'a.png').write_bytes(PNG)
        (root/'v.mp4').write_bytes(MP4)
        (root/'b.wav').write_bytes(b'RIFF1234WAVE' + bytes(44))
        (self.root/'outside.png').write_bytes(PNG + b'private')
        graph = {'1':{'inputs':{'image':'a.png [input]'}}, '2':{'inputs':{'file':'v.mp4'}},
                 '3':{'inputs':{'audio':'b.wav'}}, '4':{'inputs':{'image':'../outside.png'}},
                 '5':{'inputs':{'images':['1',0], 'audio':['3',0], 'video':['2',0]}}}
        class Request(dict):
            method = 'POST'
            async def json(self):
                return {'prompt':graph}
        capture = ref.input_middleware(self.archive, lambda:root)
        async def run(path, body):
            req = Request(user_id='u'); req.path = path
            async def handle(request):
                return web.json_response(body)
            self.assertEqual((await capture(req,handle)).status,200)
        asyncio.run(run('/api/upload/image',dict(type='input',name='a.png')))
        self.assertEqual(self.sql('SELECT count(*) FROM objects'),[(1,)])
        asyncio.run(run('/prompt',dict(prompt_id='job')))
        self.assertEqual(self.sql('SELECT count(*) FROM refs'),[(3,)])
        for file in root.iterdir(): file.unlink()
        while self.worker.process(): pass
        self.assertEqual(self.backend.upload_file.call_count,3)
        self.assertEqual(self.sql('SELECT sum(ready) FROM objects'),[(3,)])
        self.assertFalse(list(self.archive.root.glob('??/*')))
        links,_ = report.input_links(graph,'5',{(n,0):[('asset',v)] for n,v in self.sql('SELECT node,name FROM refs')},{})
        self.assertEqual(len(links.splitlines()),3)
        self.assertTrue((self.root/'outside.png').is_file())

    def test_oss_path(self):
        (self.root/'config.json').write_text(json.dumps(dict(cloud_oss_prefix='a',cloud_oss_bucket='b',cloud_server_id='220')))
        from unittest.mock import patch
        with patch.dict(report.os.environ,{},clear=True):
            url = report.reference_url(self.root/'scheduler.sqlite3',{})
            name = 'a'*64+'.png'
            self.assertEqual(url(name),'oss://b/a/private/references/220/aa/'+name)
            with self.assertRaises(ValueError): url('../other')

    def test_previous_output_links_are_scoped_by_owner_and_time(self):
        path = self.root/'custom_nodes'/'account'/'scheduler.sqlite3'
        path.parent.mkdir(parents=True)
        graph = {'1':{'class_type':'LoadVideo','inputs':{'file':'old.mp4 [output]'}},
                 '2':{'class_type':'Test Video','inputs':{'video':['1',0]}}}
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript('CREATE TABLE scheduler_jobs(prompt_id,payload,owner_id,submitted_at); CREATE TABLE scheduler_cloud_artifacts(id,ordinal,prompt_id,output_path,public_url,upload_status,source_path,created_at);')
            for idx,owner in enumerate(['a','b','a','a']):
                db.execute('INSERT INTO scheduler_jobs VALUES(?,?,?,?)',(str(idx),json.dumps([1,str(idx),graph]),owner,2))
                db.execute('INSERT INTO scheduler_cloud_artifacts VALUES(?,?,?,?,?,?,?,?)',(idx,0,str(idx),'outputs/2/video/0','https://oss/'+str(idx),'uploaded',str(self.root/'output'/'old.mp4'),idx+1))
        rows = report.detailed_rows(path,[dict(task_id='3',task_result='ok')])
        self.assertEqual(rows[0]['input_assets'],'视频1：https://oss/0')
