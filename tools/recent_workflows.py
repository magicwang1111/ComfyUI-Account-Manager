"""Index recent ComfyUI exports without exporting prompts, media or credentials."""
import argparse
from collections import Counter
from datetime import date, datetime
import hashlib
import json
from pathlib import Path
import zipfile
from PIL import Image
if __package__:
    from .workflow_inventory import LINK_KEYS, LIMIT
else:
    from workflow_inventory import LINK_KEYS, LIMIT


def documents(root, since, errors):
    for p in sorted(root.rglob('*')):
        ext = p.suffix.lower()
        if ext not in {'.json', '.png', '.zip'} or p.is_symlink() or not p.is_file():
            continue
        if datetime.fromtimestamp(p.stat().st_mtime).date() < since:
            continue
        name = str(p.relative_to(root))
        try:
            if ext == '.zip':
                with zipfile.ZipFile(p) as z:
                    remaining = 64 << 20
                    for item in z.infolist():
                        if not item.filename.lower().endswith('.json'):
                            continue
                        key = name + '!' + item.filename
                        if item.file_size > min(remaining, LIMIT):
                            errors.append(key)
                            continue
                        remaining -= item.file_size
                        try:
                            yield key, json.loads(z.read(item).decode('utf-8-sig'))
                        except (ValueError, RuntimeError, OSError, zipfile.BadZipFile):
                            errors.append(key)
            elif ext == '.png':
                with Image.open(p) as im:
                    for field in ('workflow', 'prompt'):
                        if im.info.get(field):
                            yield name, json.loads(im.info[field])
                            break
            elif p.stat().st_size <= LIMIT:
                yield name, json.loads(p.read_text('utf-8-sig'))
            else:
                errors.append(name)
        except (ValueError, RuntimeError, OSError, zipfile.BadZipFile):
            errors.append(name)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def signature(data, kinds):
    subs = {s['id']: signature(s, kinds) for s in data.get('definitions', {}).get('subgraphs', [])}
    if isinstance(data.get('nodes'), list):
        nodes = {}
        for n in data['nodes']:
            kind = n['type']
            if kind not in subs:
                kinds.append(kind)
            nodes[n['id']] = [subs.get(kind, kind), n.get('mode', 0), n.get('widgets_values', []),
                              [(i.get('name'), i.get('type')) for i in n.get('inputs', [])]]
        edges = [tuple(l[k] for k in LINK_KEYS[1:5]) if isinstance(l, dict) else tuple(l[1:5]) for l in data.get('links', [])]
    else:
        nodes, edges = {}, []
        for key, n in data.items():
            if not isinstance(n, dict) or 'class_type' not in n:
                continue
            kinds.append(n['class_type'])
            args = {}
            for field, value in n.get('inputs', {}).items():
                if isinstance(value, list) and len(value)==2 and isinstance(value[0], str) and value[0] in data and isinstance(value[1], int):
                    edges.append((value[0], value[1], key, field))
                else:
                    args[field] = value
            nodes[key] = [n['class_type'], args]
    # Include endpoint identities to distinguish shared branches even when values coincide.
    return digest([sorted(nodes.items()), sorted(edges)])


def index(root, since, registry):
    groups, errors = {}, []
    other = []
    for name, doc in documents(root, since, errors):
        data = doc.get('prompt', doc) if isinstance(doc, dict) and not isinstance(doc.get('nodes'), list) else doc
        kinds = []
        if isinstance(data, dict):
            key = signature(data, kinds)
        if not kinds:
            other.append(name)
            continue
        row = groups.setdefault(key, dict(id=key[:16], nodes=len(kinds), types=dict(Counter(kinds)),
            missing=sorted(set(kinds)-registry-{'Note', 'Fast Groups Bypasser (rgthree)'}), files=[]))
        row['files'].append(name)
    return dict(graphs=sorted(groups.values(), key=lambda row:-row['nodes']), other=other, errors=errors)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('since', type=date.fromisoformat)
    parser.add_argument('registry', type=Path)
    parser.add_argument('out', type=Path)
    args = parser.parse_args()
    report = index(args.root, args.since, set(json.loads(args.registry.read_bytes())))
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf8')
    print(len(report['graphs']), 'unique of', sum(len(r['files']) for r in report['graphs']), 'graphs,', len(report['other']), 'other')
    if report['errors']:
        raise SystemExit('Inspect unreadable entries in report')

