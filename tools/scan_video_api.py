"""Inspect video API node schemas offline. Run with the local ComfyUI Python."""
import argparse
import asyncio
import csv
from pathlib import Path
import re
import sys

PLUGINS = ('ComfyUI-Seedance', 'Comfyui-Kling-Wrapper', 'ComfyUI-Wan3.0-API',
           'ComfyUI-Happyhorse-Wrapper', 'ComfyUI-MiniMax-H3-API', 'ComfyUI-Veo3.1', 'ComfyUI-Sora2')


async def scan(root, output, plugins):
    # Check all installed plugin sources for new candidates without executing unknown plugins.
    pattern = re.compile(rb'video[_-]?(generat|task|edit|url)|(?:image|text)(?:[_-]?to[_-]?|2)video',re.I)
    candidates = set()
    roots = list((root/'custom_nodes').iterdir())
    for folder in roots:
        if folder.name in plugins or folder.name.endswith('.disabled'):
            continue
        paths = folder.rglob('*.py') if folder.is_dir() else [folder]
        for path in paths:
            if path.suffix != '.py' or {'tests','outputs','debug_outputs','.git','node_modules'}.intersection(path.parts):
                continue
            if pattern.search(path.read_bytes()):
                candidates.add(folder.name)
                break
    print(len(roots), 'entries. Additional source matches for review:',sorted(candidates))
    sys.path.insert(0, str(root))
    from comfy.cli_args import args
    args.cpu = True
    import nodes
    await nodes.init_public_apis()
    before = set(nodes.NODE_CLASS_MAPPINGS)
    failed = await nodes.init_builtin_api_nodes()
    sources = {n: Path(c.__module__.split('.')[-1]).name for n,c in nodes.NODE_CLASS_MAPPINGS.items() if n not in before}
    for plugin in plugins:
        before = set(nodes.NODE_CLASS_MAPPINGS)
        if not await nodes.load_custom_node(str(root/'custom_nodes'/plugin)):
            failed.append(plugin)
        sources.update({n: plugin for n in nodes.NODE_CLASS_MAPPINGS if n not in before})
    rows = []
    for name, source in sorted(sources.items()):
        cls = nodes.NODE_CLASS_MAPPINGS[name]
        try:
            schema = cls.INPUT_TYPES()
            fields = {k:v for group in ('required','optional') for k,v in schema.get(group,{}).items()}
            ports = [k for k,v in fields.items() if v[0]=='VIDEO']
            optional = schema.get('optional',{})
            for i in range(1,11):
                key = f'video_{i:02}'
                if key not in fields and key in optional and optional[key][0] == 'VIDEO':
                    ports.append(key)
            outputs = ','.join(map(str,cls.RETURN_TYPES))
            if source not in plugins and not ports and 'VIDEO' not in outputs and not re.search('video|motion|lip.?sync|avatar',name,re.I):
                continue
            rows.append((source,name,','.join(ports),outputs,','.join(k for k in fields if 'video' in k.lower() and k not in ports)))
        except Exception as exc:
            failed.append(f'{name} ({type(exc).__name__})')
    with output.open('w',encoding='utf-8-sig',newline='') as f:
        writer = csv.writer(f)
        writer.writerow(['module','class_type','VIDEO inputs','outputs','other video fields'])
        writer.writerows(sorted(rows))
    print(len(rows), 'schemas, failures:',failed)
    return int(bool(failed))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,default=Path(__file__).resolve().parents[3])
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--plugin',action='append',help='Additional trusted local plugin to import')
    options = parser.parse_args()
    sys.exit(asyncio.run(scan(options.root.resolve(),options.output,(*PLUGINS,*(options.plugin or [])))))
