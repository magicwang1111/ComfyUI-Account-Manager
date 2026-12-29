"""Read local workflow topology only. No worker, prompt submission or workflow export.

Run python tools/workflow_inventory.py DIRECTORY for aggregate counts. Set
AM_WORKFLOW_INVENTORY to the same directory in browser_business_canvas.py for
an in-memory structural import test against the staged editor and node registry.
"""
import argparse
from collections import Counter
import json
from pathlib import Path
import re
from uuid import uuid4
import zipfile

GPU = re.compile(r'UNETLoader|VAELoader|CheckpointLoader|SamplerCustom|KSampler|^LoaderGGUF|'
                 r'DiffusionModelLoader|^LTXV|SeedVR2Load|^CLIPLoader|^DualCLIPLoader|'
                 r'^WanVideoModelLoader|^WanVideoSampler|^LoraLoader', re.I)
LIMIT = 16 * 1024 * 1024
LINK_KEYS = ('id', 'origin_id', 'origin_slot', 'target_id', 'target_slot', 'type')


def documents(root, counts):
    from PIL import Image
    for path in root.rglob('*'):
        suffix = path.suffix.lower()
        if suffix not in {'.png', '.json', '.zip'} or path.is_symlink() or not path.is_file():
            continue
        try:
            if suffix == '.png':
                with Image.open(path, formats=['PNG']) as image:
                    raw = image.info.get('workflow')
                    if raw is None:
                        counts['png_without_graph'] += 1
                    elif len(raw) <= LIMIT:
                        yield json.loads(raw)
                    else:
                        counts['oversize'] += 1
            elif suffix == '.json':
                if path.stat().st_size <= LIMIT:
                    yield json.loads(path.read_text('utf-8-sig'))
                else:
                    counts['oversize'] += 1
            else:
                with zipfile.ZipFile(path) as archive:
                    remaining = 64 * 1024 * 1024
                    for item in archive.infolist():
                        if not item.filename.lower().endswith('.json'):
                            continue
                        if item.file_size >= 2_000_000 or item.file_size > remaining:
                            counts['oversize'] += 1
                            continue
                        remaining -= item.file_size
                        try:
                            yield json.loads(archive.read(item).decode('utf-8-sig'))
                        except (ValueError, RuntimeError, OSError, zipfile.BadZipFile):
                            counts['invalid_entry'] += 1
        except (OSError, ValueError, RuntimeError, SyntaxError, Image.DecompressionBombError, zipfile.BadZipFile):
            counts['invalid_file'] += 1


def number(value):
    if type(value) is not int or not -2**31 <= value < 2**31:
        raise ValueError
    return value


def label(value, fallback='*'):
    return value if isinstance(value, str) and re.fullmatch(r'[-a-zA-Z_0-9 .+*,()]{1,128}', value) else fallback


def topology(data, references=None):
    """Build a fresh graph from explicit fields. Never forward arbitrary node metadata."""
    subs = data.get('definitions', {}).get('subgraphs', [])
    references = dict(references or {})
    references.update({sub['id']: str(uuid4()) for sub in subs})
    links, nodes = [], []
    for link in data.get('links', []):
        values = [link[k] for k in LINK_KEYS] if isinstance(link, dict) else link
        links.append([*(number(i) for i in values[:5]), label(values[5])])
    for index, node in enumerate(data['nodes']):
        kind = references.get(node['type']) or label(node['type'], 'UNKNOWN')
        inputs = [dict(name=label(p['name'], 'input'), type=label(p['type']),
                       link=number(p['link']) if p.get('link') is not None else None)
                  for p in node.get('inputs', [])]
        outputs = [dict(name=label(p['name'], 'output'), type=label(p['type']),
                        links=[number(i) for i in p.get('links') or []])
                   for p in node.get('outputs', [])]
        nodes.append(dict(id=number(node['id']), type=kind, pos=[350*(index % 6), 500*(index // 6)],
                          size=[300, 400], flags={}, order=index, mode=0, inputs=inputs, outputs=outputs,
                          properties={}))
    last_node = max((node['id'] for node in nodes), default=0)
    last_link = max((link[0] for link in links), default=0)
    graph = dict(nodes=nodes, groups=[], config={}, extra={})
    if subs:
        graph['definitions'] = {'subgraphs': [topology(sub, references) for sub in subs]}
    if data.get('id') in references:
        graph.update(id=references[data['id']], version=1, revision=0, name='Subgraph', widgets=[],
                     state=dict(lastNodeId=last_node, lastLinkId=last_link, lastGroupId=0, lastRerouteId=0),
                     links=[dict(zip(LINK_KEYS, link)) for link in links])
        for side in ('input', 'output'):
            graph[side+'Node'] = dict(id=number(data[side+'Node']['id']), bounding=[0, 0, 200, 200])
            graph[side+'s'] = [dict(id=str(uuid4()), name=label(p['name'], side), type=label(p['type']),
                                    linkIds=[number(i) for i in p.get('linkIds') or []])
                               for p in data[side+'s']]
    elif data.get('version') == 0.4:
        graph.update(version=0.4, last_node_id=last_node, last_link_id=last_link, links=links)
    else:
        raise ValueError
    return graph


def inventory(root, counts, backend=None):
    if not root.is_dir():
        raise ValueError('Provide a workflow directory')
    for data in documents(root, counts):
        try:
            if not isinstance(data, dict):
                counts['other'] += 1
                continue
            editor = isinstance(data.get('nodes'), list)
            if editor:
                pending = [data]
                kinds = set()
                while pending:
                    part = pending.pop()
                    kinds.update(n['type'] for n in part['nodes'])
                    pending.extend(part.get('definitions', {}).get('subgraphs', []))
            else:
                kinds = {n['class_type'] for n in data.get('prompt', data).values()
                         if isinstance(n, dict) and 'class_type' in n}
            if not kinds:
                counts['other'] += 1
                continue
            counts['total'] += 1
            if any(GPU.search(k) for k in kinds):
                counts['model_loader_or_sampler'] += 1
                continue
            if not editor:
                counts['api_only'] += 1
                if backend is not None:
                    counts['api_classes_found' if kinds <= backend else 'api_missing'] += 1
                continue
            graph = topology(data)
            counts['editor'] += 1
            if 'definitions' in graph:
                counts['with_subgraphs'] += 1
            yield graph
        except (AttributeError, ValueError, KeyError, IndexError, TypeError, RecursionError):
            counts['unsupported'] += 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    stats = Counter()
    for _ in inventory(parser.parse_args().directory, stats):
        pass
    print(json.dumps(stats, sort_keys=True))
