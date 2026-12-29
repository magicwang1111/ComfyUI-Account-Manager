"""Closed set of CPU-only image operations for the staff pilot.

The gateway must scope client IDs and image ownership to the signed-in user.
LoadImage accepts only single-frame PNGs normalized by the upload service.
"""
import math
import re

MAX_SIDE = 2048
MAX_NODES = 32
MAX_PIXELS = 32 * 1024 * 1024
OUTPUTS = {'SaveImage', 'PreviewImage'}
SOURCES = {'EmptyImage', 'LoadImage'}
WIDGETS = {
    'EmptyImage': ('width', 'height', 'batch_size', 'color'),
    'LoadImage': ('image',),
    'SaveImage': ('filename_prefix',),
    'PreviewImage': (), 'ImageInvert': (), 'ImagePass': (),
    'ImageScale': ('upscale_method', 'width', 'height', 'crop'),
    'ImageCrop': ('width', 'height', 'x', 'y'),
    'ImageFlip': ('flip_method',), 'ImageRotate': ('rotation',),
}
CLASSES = frozenset(WIDGETS)
CHOICES = {
    'upscale_method': ('nearest-exact', 'bilinear', 'area', 'bicubic', 'lanczos'),
    'crop': ('disabled', 'center'),
    'flip_method': ('x-axis: vertically', 'y-axis: horizontally'),
    'rotation': ('none', '90 degrees', '180 degrees', '270 degrees'),
}
BOUNDS = {'width': (1, MAX_SIDE), 'height': (1, MAX_SIDE), 'batch_size': (1, 1),
          'x': (0, MAX_SIDE - 1), 'y': (0, MAX_SIDE - 1), 'color': (0, 0xFFFFFF)}
NAMES = {'image': r'[0-9a-f]{32}\.png', 'filename_prefix': r'[a-zA-Z0-9_-]{1,48}'}


def _require(ok):
    if not ok:
        raise ValueError('invalid_cpu_prompt')


def _matches(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _graph(prompt):
    _require(isinstance(prompt, dict) and 1 <= len(prompt) <= MAX_NODES)
    graph, parents = {}, {}
    for key, node in prompt.items():
        _require(_matches(key, r'[1-9][0-9]{0,7}') and isinstance(node, dict))
        kind, fields = node.get('class_type'), node.get('inputs')
        _require(isinstance(kind, str) and kind in CLASSES and isinstance(fields, dict))
        clean = {}
        if kind not in SOURCES:
            socket = 'images' if kind in OUTPUTS else 'image'
            link = fields.get(socket)
            _require(isinstance(link, list) and len(link) == 2 and isinstance(link[0], str)
                     and link[0] in prompt and type(link[1]) is int and link[1] == 0)
            clean[socket] = [link[0], 0]
            parents[key] = link[0]
        for field in WIDGETS[kind]:
            value = fields.get(field)
            if field in BOUNDS:
                low, high = BOUNDS[field]
                _require(type(value) is int and low <= value <= high)
            elif field in CHOICES:
                _require(isinstance(value, str) and value in CHOICES[field])
            else:
                _require(_matches(value, NAMES[field]))
            clean[field] = value
        _require(fields.keys() == clean.keys())
        graph[key] = dict(class_type=kind, inputs=clean)

    # Each node has at most one parent. Require every node to reach a real output.
    sizes = {}
    def pixels(key):
        if key in sizes:
            return sizes[key]
        kind, fields = graph[key]['class_type'], graph[key]['inputs']
        size = MAX_SIDE ** 2
        if key in parents:
            parent = parents[key]
            _require(graph[parent]['class_type'] not in OUTPUTS)
            sizes[key] = None
            _require(sizes.get(parent, 0) is not None)
            size = pixels(parent)
        if kind in ('ImageScale', 'EmptyImage'):
            size = fields['width'] * fields['height']
        if kind == 'ImageCrop':
            size = min(size, fields['width'] * fields['height'])
        sizes[key] = size
        return size

    for key, node in graph.items():
        if node['class_type'] in OUTPUTS:
            pixels(key)
    _require(len(sizes) == len(graph) and sum(sizes.values()) <= MAX_PIXELS)
    return graph


def _workflow(graph, source):
    """Reconstruct LiteGraph data, keeping bounded positions only. No extension state."""
    _require(isinstance(source, dict))
    nodes = source.get('nodes', [])
    _require(isinstance(nodes, list) and len(nodes) <= MAX_NODES)
    positions = {}
    for node in nodes:
        _require(isinstance(node, dict) and type(node.get('id')) is int)
        key = str(node['id'])
        _require(key in graph and node.get('type') == graph[key]['class_type'])
        pos = node.get('pos')
        if (isinstance(pos, list) and len(pos) == 2
                and all(type(x) in (int, float) and -100000 <= x <= 100000 and math.isfinite(x) for x in pos)):
            positions[key] = list(pos)
    links, incoming, outgoing = [], {}, {key: [] for key in graph}
    for key, node in graph.items():
        kind = node['class_type']
        if kind in SOURCES:
            continue
        socket = 'images' if kind in OUTPUTS else 'image'
        parent = node['inputs'][socket][0]
        index = len(links) + 1
        links.append([index, int(parent), 0, int(key), 0, 'IMAGE'])
        incoming[key] = [dict(name=socket, type='IMAGE', link=index)]
        outgoing[parent].append(index)
    result = []
    for index, (key, node) in enumerate(graph.items()):
        kind = node['class_type']
        result.append(dict(id=int(key), type=kind, order=index, mode=0, flags={},
                           pos=positions.get(key, [140+380*(index % 4), 130+440*(index // 4)]),
                           size=[300, 340 if kind in OUTPUTS else 200],
                           inputs=incoming.get(key, []),
                           outputs=[] if kind in OUTPUTS else [dict(name='IMAGE', type='IMAGE', links=outgoing[key])],
                           properties={'Node name for S&R': kind},
                           widgets_values=[node['inputs'][field] for field in WIDGETS[kind]]))
    return dict(last_node_id=max(map(int, graph)), last_link_id=len(links), nodes=result,
                links=links, groups=[], config={}, extra={}, version=0.4)


def clean_prompt(body: dict) -> dict:
    _require(isinstance(body, dict) and _matches(body.get('client_id'), r'[a-zA-Z0-9_-]{1,64}'))
    result = dict(client_id=body['client_id'], prompt=_graph(body.get('prompt')))
    extra = body.get('extra_data', {})
    _require(isinstance(extra, dict))
    info = extra.get('extra_pnginfo', {})
    _require(isinstance(info, dict))
    if 'workflow' in info:
        workflow = _workflow(result['prompt'], info['workflow'])
        result['extra_data'] = dict(extra_pnginfo=dict(workflow=workflow))
    return result


DEFAULT_WORKFLOW = _workflow({
    '1': dict(class_type='EmptyImage', inputs=dict(width=512, height=320, batch_size=1, color=0x105EDA)),
    '2': dict(class_type='PreviewImage', inputs=dict(images=['1', 0])),
}, {})
