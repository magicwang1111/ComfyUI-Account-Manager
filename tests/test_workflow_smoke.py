from tools.workflow_smoke import minimum_video_lengths, modality_cases
from monitor.canvas_business import clean_prompt


def test_duration_controls():
    def schema(rule):
        return {'input': {'required': {'duration': rule}}}
    registry = {'Test OmniVideo': schema(['COMBO', {'options': ['auto', '10', '3']}]),
                'Test To Video': schema([[-1, 4, 2]]), 'Test Omni-to-Video': schema([['-1','4']])}
    graph = {str(i): dict(class_type=k, inputs={'duration': 10}) for i,k in enumerate(registry)}
    graph['2']['inputs']['omni_reference_task_type'] = 'edit'
    graph['3'] = dict(class_type='Video Slice', inputs={'duration': 15})
    result, lengths = minimum_video_lengths(graph, registry)
    assert lengths == {'0': '3', '1': 2, '2': '-1'}
    assert result['2']['inputs']['ratio'] == 'adaptive'
    assert result['3'] == graph['3'] and graph['0']['inputs']['duration'] == 10


def test_modalities():
    cases = modality_cases()
    assert len(cases) == 5
    for graph in cases.values():
        assert clean_prompt({'prompt': graph})['prompt'] == graph
