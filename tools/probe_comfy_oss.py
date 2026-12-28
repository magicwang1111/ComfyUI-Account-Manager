"""Probe the configured OSS buckets without starting ComfyUI or submitting jobs."""
import argparse
import importlib
import io
import json
import os
from pathlib import Path
import re
import sys
import time
import types
import uuid
from xml.etree import ElementTree

import oss2
from PIL import Image


def check(ok, label):
    if not ok:
        raise RuntimeError(label)


def denial(exc):
    if isinstance(exc, oss2.exceptions.AccessDenied):
        ec = str(exc.details.get('EC', ''))
        print('Denied', exc.request_id, ec if re.fullmatch('[0-9-]+', ec) else '', flush=True)



def probe(client, bucket, prefix, payload, media=None):
    key = prefix.strip('/') + '/oss-check-' + uuid.uuid4().hex + '.png'
    started = time.monotonic()
    codes = []
    success = False
    put = False
    def response(r, **kwargs):
        code = ''
        if r.status_code >= 400:
            try:
                code = ElementTree.fromstring(r.content).findtext('Code', '')
            except ElementTree.ParseError:
                pass
        codes.append((r.request.method, r.status_code, code))
    try:
        if media:
            client.session.hooks['response'].append(response)
            obj = client.upload(key, media, timeout=20)
            put = True
            result = client.session.get(obj.url, timeout=20, allow_redirects=False)
            check(result.status_code == 200 and result.content == payload, 'read failed')
        else:
            result = client.put_object(key, payload, headers={'Content-Type': 'image/png'})
            put = True
            codes.append(('PUT', result.status, ''))
            result = client.get_object(key)
            codes.append(('GET', result.status, ''))
            check(result.read() == payload, 'read failed')
        success = True
    except Exception as exc:
        denial(exc)
        codes.append((type(exc).__name__, getattr(exc, 'status', 0), getattr(exc, 'code', '')))
    finally:
        if put or not any(isinstance(s, int) and 400 <= s < 500 for _, s, _ in codes):
            try:
                if media:
                    client.delete(key, timeout=20)
                else:
                    deleted = client.delete_object(key)
                    codes.append(('DELETE', deleted.status, ''))
            except Exception as exc:
                success = False
                print('Check cleanup:', bucket, key, type(exc).__name__, flush=True)
    print(bucket, 'OK' if success else 'FAILED', round(time.monotonic()-started, 3),
          [(m, s, c if re.fullmatch('[A-Za-z0-9_]{1,64}', str(c)) else '') for m,s,c in codes], flush=True)
    return success


def main(root):
    if os.name == 'nt':
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, 'Environment') as env:
            for k in ('OSS_ACCESS_KEY_ID','OSS_ACCESS_KEY_SECRET'):
                os.environ[k] = winreg.QueryValueEx(env,k)[0]
    pkg = types.ModuleType('wan_probe')
    pkg.__path__ = [str(root/'ComfyUI-Wan3.0-API')]
    sys.modules[pkg.__name__] = pkg
    config = importlib.import_module('wan_probe.config').load_oss_config()
    wan = importlib.import_module('wan_probe.oss_client')
    expected = (os.environ['OSS_ACCESS_KEY_ID'], os.environ['OSS_ACCESS_KEY_SECRET'])
    check((config.access_key_id,config.access_key_secret)==expected, 'WAN config mismatch')
    check((config.bucket,config.endpoint)==('goumee-coze','oss-cn-hangzhou.aliyuncs.com'), 'unexpected target')
    data = json.loads((root/'ComfyUI-Video-Preprocess/config.json').read_text(encoding='utf-8-sig'))
    buf = io.BytesIO()
    Image.new('RGB',(16,16),(42,145,170)).save(buf,'PNG')
    payload = buf.getvalue()
    with wan.OssClient(config) as client:
        ok = probe(client, config.bucket, config.prefix, payload, wan.MediaBlob(payload,'image/png','png'))
    for prefix,bucket,region in [('', 'hh-video-assets','hangzhou'), ('ims_', 'ims-subtitle-gm-bj','beijing')]:
        endpoint = f'https://oss-cn-{region}.aliyuncs.com'
        check(data[prefix+'oss_bucket']==bucket and data[prefix+'oss_endpoint']==endpoint,'unexpected target')
        auth = tuple(data[prefix+'oss_access_key_'+field] for field in ('id','secret'))
        check(auth==expected, 'video config mismatch')
        client = oss2.Bucket(oss2.Auth(*auth), endpoint, bucket, connect_timeout=20)
        try:
            matched = client.get_bucket_location().location == 'oss-cn-' + region
            print(bucket, 'region check', matched, flush=True)
            ok = matched and ok
        except oss2.exceptions.OssError as exc:
            print(bucket, 'region check', exc.status, type(exc).__name__, flush=True)
            denial(exc)
            ok = False
        for job in (['subtitle-erase', 'logo-erase'] if prefix else ['face-desensitize']):
            print(job, flush=True)
            ok = probe(client, bucket, f'video-preprocess/{job}/{uuid.uuid4().hex}', payload) and ok
    return 0 if ok else 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('custom_nodes', type=Path)
    sys.exit(main(parser.parse_args().custom_nodes.resolve()))
