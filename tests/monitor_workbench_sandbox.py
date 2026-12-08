"""Isolated workbench + business servers for browser verification, no production data."""
import argparse
import asyncio
import json
from pathlib import Path
import tempfile

import aiohttp
from aiohttp.test_utils import TestServer
from monitor.api import create_app, STATE
from monitor.config import Config
from monitor.admin_bridge import AdminBridge
from test_monitor_http import fixture_files
from test_port_upload import make_app, token

async def run(info):
    with tempfile.TemporaryDirectory(prefix='am-workbench-browser-') as directory:
        root=Path(directory)
        source,users,target,records,password=fixture_files(root)
        records['root']=records.pop('a');users.write_text(json.dumps(records))
        business_root=root/'business';business_root.mkdir()
        app,_,uploads=make_app(business_root)
        business=TestServer(app);await business.start_server()
        config=Config(source,users,target,upload_dir=business_root/'uploads')
        monitor=create_app(config,background=False);state=monitor[STATE]
        state.syncer.tick();state.snapshot=state.sample_once()
        state.administration=AdminBridge(business_root/'admin_bridge.key',[business.port])
        server=TestServer(monitor);await server.start_server();config.port=server.port
        async with aiohttp.ClientSession() as client:
            form=aiohttp.FormData();form.add_field('image',b'test'*25000,filename='sample.mp4',content_type='video/mp4')
            async with client.post(business.make_url('/upload/image'),data=form,headers={'Authorization':'Bearer '+token()}) as response:
                assert response.status==200
        await uploads.flush()
        info.write_text(json.dumps({'url':str(server.make_url('')),'username':'admin','password':password}))
        print('isolated workbench ready',flush=True)
        try: await asyncio.Event().wait()
        finally: await server.close();await business.close()

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--info',type=Path,required=True)
    asyncio.run(run(parser.parse_args().info))
