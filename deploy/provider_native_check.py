"""Offline registry, SDK, argument and configuration checks in the provider jail."""
import inspect
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import provider_native as native


def verify(key, work):
    registry = native.setup(key, work)
    assert registry
    for name, cls in registry.items():
        if key == 'qimage':
            fields = cls.GET_NODE_INFO_V1()['input']
            method = cls.execute
        else:
            fields = cls.INPUT_TYPES()
            method = getattr(cls(), cls.FUNCTION)
            assert len(cls.RETURN_TYPES) == len(native.rpc.HANDLERS[name][2]), name
        required = fields['required']
        inspect.signature(method).bind(**dict.fromkeys(required))
        for k,spec in {**required, **fields.get('optional',{})}.items():
            if len(spec)>1 and isinstance(spec[1],dict) and 'default' in spec[1] and k!='local_video':
                try:
                    native.check_value(spec[1]['default'], spec, work)
                except Exception:
                    raise ValueError((name,k)) from None
    mod = sys.modules[cls.__module__]
    if key == 'mps':
        assert mod.mps_client and mod.CosS3Client
    if key in ('mediakit','prep','horse','subtitle'):
        import oss2
    if key == 'las':
        import tos
    if key == 'subtitle':
        assert b' subtitles ' in subprocess.check_output(['ffmpeg','-hide_banner','-filters'])
        assert Path('/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc').is_file()
    if key == 'prep':
        from aliyunsdkcore.client import AcsClient
    if not os.environ.get('AM114_ACCEPTANCE'):
        if key == 'mps':
            mod.create_clients(mod.load_config())
        elif key in ('mediakit','las','minih'):
            assert mod.load_config()
        elif key == 'qimage':
            assert mod.api.connection()[0].startswith('https://')
        elif key == 'speech':
            assert mod.load_api_key()
        elif key == 'horse':
            assert mod._resolve_config()['oss_bucket']
        elif key == 'subtitle':
            cfg = mod.load_tencent_cloud_config()
            assert cfg.has_cos_output() and cfg.has_oss_config()
        elif key == 'prep':
            assert mod.face_desensitize.config({}) and mod.subtitle_erase.credentials({})
    print('ready', key, len(registry))


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(dir='/tmp') as folder:
        verify(sys.argv[1], Path(folder))
