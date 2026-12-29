"""Offline, single-use check inside the provider's own service jail.

Exit 0 if a primary configuration parses. Optional capabilities are separate.
This does not verify network access, credentials, model access or generation.
Run with PrivateNetwork=yes for a standalone oneshot.
"""
import json
import os
from pathlib import Path
import sys
import tempfile

if __package__:
    from . import provider_runtime as runtime
else:
    import provider_runtime as runtime

PLUGINS = dict(llm=runtime.LLM, wan=runtime.WAN, seedance=runtime.SEED,
               kling=runtime.KLING, gpt=runtime.GPT, banana=runtime.BANANA,
               dream=runtime.DREAM, tts=runtime.TTS)
TENCENT = ('tencent_secret_id', 'tencent_secret_key', 'tencent_sub_app_id')
OSS = ('oss_access_key_id', 'oss_access_key_secret', 'oss_bucket')


def module(name):
    return sys.modules[runtime.PACKAGE + '.' + name]


def probe(key, credential, flags):
    nodes = module('nodes')
    data = json.loads(credential.read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict):
        return False

    def test(name, resolve, required=()):
        # Only literal, locally defined labels may enter the status report.
        try:
            ok = bool(resolve())
        except Exception:
            ok = False
        flags[name] = ok
        if not ok:
            for field in required:
                if not str(data.get(field) or '').strip():
                    flags['missing_' + field] = True
        return ok

    if key == 'llm':
        vapeur = test('vapeur', lambda: module('llm').resolve_runtime_config()['api_key'],
                      ('VAPEUR_API_KEY',))
        bailian = test('bailian', lambda: module('bailian').resolve_bailian_config()['base_url']
                       == 'https://' + runtime.provider_bailian.configured(credential, 'BAILIAN_BASE_URL'), ('BAILIAN_API_KEY',))
        return vapeur or bailian
    if key == 'wan':
        cfg = module('config')
        test('oss', lambda: cfg.load_oss_config(data) and runtime.oss_host(credential), OSS)
        test('happywan', lambda: module('happywan_nodes')._api_config(data))
        selected = cfg.load_provider(data)
        parsers = {'tencent': cfg.load_tencent_config, 'vapeur': cfg.load_vapeur_config,
                   'bailian': cfg.load_bailian_config, 'opc': cfg.load_opc_config,
                   'kuaizi': cfg.load_kuaizi_config}
        for name, parser in parsers.items():
            test(name, lambda: parser(data), TENCENT if name == 'tencent' else (name + '_api_key',))
        return test('wan_selected', lambda: flags[selected])
    if key == 'seedance':
        def upload_config():
            options = nodes._create_public_upload_config()
            return all(options.get(k) for k in (*OSS, 'oss_endpoint')) and runtime.oss_host(credential)

        test('oss', upload_config, (*OSS, 'oss_endpoint'))
        las = nodes._resolve_api_provider(data) == 'las'
        resolve_key = nodes._resolve_las_api_key if las else nodes._resolve_api_key
        fields = ('las_api_key',) if las else ('api_key',)
        url = nodes.DEFAULT_LAS_BASE_URL if las else nodes.DEFAULT_BASE_URL
        generation = test('generation', lambda: resolve_key(data) and nodes._resolve_base_url(data) == url
                          and nodes._resolve_request_timeout(data) and nodes._resolve_poll_interval(data), fields)

        def asset_config():
            nodes._resolve_asset_timeout(data)
            nodes._resolve_asset_poll_interval(data)
            nodes._resolve_asset_wait_timeout(data)
            if las:
                return resolve_key(data) and nodes._resolve_base_url(data) == url
            return (nodes._resolve_access_key_id(data) and nodes._resolve_secret_access_key(data)
                    and nodes._resolve_asset_base_url(data) == nodes.DEFAULT_ASSET_BASE_URL)

        assets = test('assets', asset_config, fields if las else ('access_key_id', 'secret_access_key'))
        return generation or assets
    if key == 'kling':
        test('oss', lambda: nodes._resolve_oss_upload_config() and runtime.oss_host(credential),
             (*OSS, 'oss_endpoint'))
        official = test('official', lambda: nodes._resolve_api_key(data) or
                        (nodes._resolve_access_key(data) and nodes._resolve_secret_key(data)),
                        ('api_key', 'access_key', 'secret_key'))
        tencent = test('tencent', lambda: nodes._resolve_tencent_secret_id(data) and
                       nodes._resolve_tencent_secret_key(data) and nodes._resolve_tencent_sub_app_id(data), TENCENT)
        vapeur = test('vapeur', lambda: nodes._resolve_vapeur_api_key(data), ('vapeur_api_key',))
        return official or tencent or vapeur
    if key == 'banana':
        vapeur = test('vapeur', lambda: nodes._resolve_runtime_client_kwargs('vapeur')['api_key'], ('vapeur_api_key',))
        aihub = test('aihubmix', lambda: nodes._resolve_runtime_client_kwargs('aihubmix')['api_key'], ('aihubmix_api_key',))
        return vapeur or aihub
    if key == 'gpt':
        return test('image', lambda: nodes._resolve_runtime_client_kwargs()['api_key'], ('api_key',))
    if key == 'dream':
        return test('image', lambda: nodes.load_config()['api_key'], ('api_key',))
    if key == 'tts':
        return test('speech', nodes.load_api_key, ('api_key',))
    return False


def offline(event, args):
    if event in ('socket.connect', 'socket.sendto', 'socket.sendmsg', 'socket.getaddrinfo',
                 'socket.gethostbyname', 'socket.gethostbyaddr', 'socket.getnameinfo'):
        raise PermissionError('Offline check')


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in PLUGINS:
        print('argument_valid=no')
        return 2
    key = sys.argv[1]
    # Suppress plugin/native output even during interpreter shutdown.
    report = os.dup(1)
    with open(os.devnull, 'wb') as null:
        os.dup2(null.fileno(), 1)
        os.dup2(null.fileno(), 2)
    sys.addaudithook(offline)
    flags = {'registry': False, 'configured': False}
    try:
        directory = os.environ['CREDENTIALS_DIRECTORY']
        with tempfile.TemporaryDirectory(dir='/tmp') as work:
            flags['registry'] = bool(runtime.load_registry(PLUGINS[key], directory, work))
            if flags['registry']:
                flags['configured'] = probe(key, Path(directory) / 'config.local.json', flags)
    except (Exception, SystemExit):
        flags['configured'] = False
    with os.fdopen(report, 'w', encoding='ascii') as output:
        print(' '.join(name + ('=yes' if ok else '=no') for name, ok in flags.items()), file=output)
    return 0 if flags['configured'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
