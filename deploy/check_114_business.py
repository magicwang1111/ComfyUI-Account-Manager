"""Synthetic, isolated slot 9 only. Run via stdin under am114mon with monitor/deps on PYTHONPATH."""
import asyncio
import json
from pathlib import Path
import subprocess
import tempfile

import aiohttp


def node(kind,**inputs):
    return {'class_type':kind,'inputs':inputs}


async def check():
    connector=aiohttp.UnixConnector(path='/run/am114-canvas-9/editor.sock')
    async with aiohttp.ClientSession(base_url='http://localhost',connector=connector) as web:
        roster=(await (await web.get('/am114/nodes')).json())['nodes']
        classes=await (await web.get('/api/object_info')).json()
        assert {r['name'] for r in roster}==set(classes)
        assert all(set(row)=={'name','display','source','category','mode','output'} for row in roster)
        print('registry',len(roster))

        async def job(label,graph):
            response=await web.post('/api/prompt',json={'prompt':graph})
            if response.status!=200:
                print(label, response.status)
                if response.content_type=='application/json':
                    result=await response.json()
                    print([item.get('type') for value in result.get('node_errors',{}).values() for item in value['errors']])
                raise RuntimeError(label)
            pid=(await response.json())['prompt_id']
            for _ in range(200):
                await asyncio.sleep(.2)
                result=await (await web.get('/api/history/'+pid)).json()
                if pid in result:
                    info=result[pid]
                    if info['status']['status_str']!='success':
                        print([m[1].get('exception_type') for m in info['status']['messages'] if m[0]=='execution_error'])
                        raise RuntimeError(label)
                    print(label,'passed')
                    return info['outputs']
            raise TimeoutError(label)

        async def upload(kind, ext, *args):
            with tempfile.TemporaryDirectory() as tmp:
                path=Path(tmp)/('synthetic.'+ext)
                subprocess.run(['/opt/am114-business/bin/ffmpeg','-nostdin','-v','error','-f','lavfi','-i',*args,str(path)],check=True)
                form=aiohttp.FormData()
                form.add_field(kind,path.read_bytes(),filename=path.name)
                result=await web.post('/api/upload/'+kind,data=form)
                assert result.status==200,(kind,result.status)
                return (await result.json())['name']

        image=await upload('image','png','color=blue:s=64x48:d=1','-frames:v','1','-threads','1')
        audio=await upload('audio','wav','sine=frequency=220:duration=1')
        video=await upload('video','mp4','color=blue:s=160x120:r=10:d=1','-c:v','libx264','-threads','1')
        outputs=await job('text and dimensions',{
            '1':node('CR Text',text='synthetic'),
            '2':node('Show any [Crystools]',any_value=['1',0],console=False,display=True,prefix=''),
            '3':node('LoadImage',image=image),
            '4':node('Get resolution [Crystools]',image=['3',0]),
        })
        assert outputs['2']['text']==['synthetic'] and outputs['4']['text']==['64x48']
        await job('batch',{'1':node('Load Image Batch',folder='input',pattern=image,mode='single_image',
                                   seed=0,index=0,allow_RGBA_output=False),'2':node('PreviewImage',images=['1',0])})
        data={'version':1,'items':[{'kind':'image','file':image}]}
        await job('MediaInput expand',{
            '1':node('MediaInput.Files',manifest=json.dumps(data)),
            '2':node('MediaInput.PickImage',media=['1',0],index=1),
            '3':node('PreviewImage',images=['2',0]),
        })
        await job('audio trim',{'1':node('LoadAudio',audio=audio),
            '2':node('Audio Cut (mtb)',audio=['1',0],offset=100.,length=350.),
            '3':node('SaveAudio',audio=['2',0],filename_prefix='synthetic')})
        await job('video',{'1':node('LoadVideo',file=video),
            '2':node('Video Preprocess Remove Audio',video=['1',0]),
            '3':node('SaveVideo',video=['2',0],filename_prefix='synthetic',format='mp4',codec='h264')})


asyncio.run(check())
