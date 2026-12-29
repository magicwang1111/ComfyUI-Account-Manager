import json
from collections import Counter
import zipfile

from tools.workflow_inventory import inventory


def test_workflow_inventory(tmp_path):
    private = 'test_value_that_must_stay_local'
    graph = dict(nodes=[dict(id=1, type='LoadImage', title=private, properties={'x': private},
                             widgets_values=[private], outputs=[dict(name='IMAGE', type='IMAGE', links=[1])]),
                        dict(id=2, type='PreviewImage', inputs=[dict(name='images', type='IMAGE', link=1)])],
                 links=[[1, 1, 0, 2, 0, 'IMAGE']], version=0.4, extra={'comment': private})
    (tmp_path/'basic.json').write_text(json.dumps(graph))
    with zipfile.ZipFile(tmp_path/'graphs.zip', 'w') as archive:
        archive.writestr('../not_extracted.json', json.dumps(graph))
        archive.writestr('invalid.json', '{')
        archive.writestr('model.json', json.dumps({'1': {'class_type': 'KSampler'}}))
        archive.writestr('api.json', json.dumps({'1': {'class_type': 'LoadImage', 'inputs': {'image': private}}}))
    counts = Counter()
    result = list(inventory(tmp_path, counts, {'LoadImage'}))
    assert counts == dict(total=4, editor=2, model_loader_or_sampler=1, invalid_entry=1,
                          api_only=1, api_classes_found=1)
    assert private not in json.dumps(result)
    assert result[0] == result[1] and result[0]['links'] == graph['links']
