import json

from tools.workflow_inventory import inventory


def test_inventory_redacts_inputs_and_records_each_error(tmp_path):
    good = tmp_path / 'api.json'
    good.write_text(json.dumps({'prompt': {'1': {'class_type': 'SaveImage', 'inputs': {'filename_prefix': 'private-demo'}}}}))
    ui = tmp_path / 'ui.json'
    ui.write_text(json.dumps({'nodes': [{'type': 'Example'}, {'type': 'Example'}],
                              'definitions': {'subgraphs': [{'nodes': [{'type': 'Nested'}]}]}}))
    broken = tmp_path / 'broken.json'
    broken.write_text('{')
    result = inventory([good, ui, broken])
    assert result['errors'] == result['needs_review'] == 1
    assert result['review_file_counts'] == {'Example': 1, 'Nested': 1}
    assert 'private-demo' not in json.dumps(result)
    assert result['files'][0]['review'] == []
    assert result['files'][2]['error'] == 'JSONDecodeError'
