from datetime import date
import json
import zipfile
from tools.recent_workflows import index


def test_recent(tmp_path):
    n = dict(type='Example', id=1, widgets_values=['private'])
    graph = dict(nodes=[n], links=[])
    (tmp_path/'editor.json').write_text(json.dumps(graph))
    with zipfile.ZipFile(tmp_path/'copy.zip', 'w') as archive:
        n['pos'] = [1, 2]
        archive.writestr('same.json', json.dumps(graph))
        n['mode'] = 2
        archive.writestr('different.json', json.dumps(graph))
        archive.writestr('broken.json', 'x')
    report = index(tmp_path, date.today(), {'Example'})
    assert sorted(len(r['files']) for r in report['graphs']) == [1, 2]
    assert report['errors'] == ['copy.zip!broken.json']
    assert 'private' not in json.dumps(report)
    assert not index(tmp_path, date.max, set())['graphs']
