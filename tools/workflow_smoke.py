"""Prepare non-billable smoke prompts for the networkless 114 acceptance canvas."""
from copy import deepcopy


def minimum_video_lengths(graph, registry):
    """Copy an API prompt and minimize generator durations, keeping enum types intact."""
    result = deepcopy(graph)
    durations = {}
    for key, node in result.items():
        kind, fields = node['class_type'], node['inputs']
        if not kind.lower().endswith(('2video', 'to video', 'to-video', 'omnivideo')):
            continue
        spec = registry[kind]['input']
        rule = spec.get('required', {}).get('duration') or spec.get('optional', {}).get('duration')
        if not rule:
            continue
        choices = rule[1]['options'] if rule[0] == 'COMBO' else rule[0]
        if not isinstance(choices, list) or isinstance(fields.get('duration'), list):
            raise ValueError(f'Check duration control at node {key}')
        if fields.get('omni_reference_task_type') == 'edit':
            # Edit output follows its source. Use a four-second source in the fixture.
            selected = next(v for v in choices if str(v) == '-1')
            fields['ratio'] = 'adaptive'
        else:
            selected = min((v for v in choices if str(v).isdigit() and int(v) > 0), key=int)
        fields['duration'] = durations[key] = selected
    return result, durations


def modality_cases():
    def node(kind, **kwargs):
        return {'class_type': kind, 'inputs': kwargs}

    image = node('LoadImage', image='synthetic.png')
    video = node('LoadVideo', file='synthetic.mp4')
    prompt = 'Six glossy ceramic balls bouncing in a cream studio. Fixed camera.'
    cases = {}
    for label, use_image in [('text_image', False), ('image_image', True)]:
        graph = {'2': node('ComfyUI-Seedream 5.5', prompt=prompt, size='1K', output_format='png'),
                 '3': node('ComfyUI-Seedream Save Image', images=['2', 0])}
        if use_image:
            graph['1'] = deepcopy(image)
            graph['2']['inputs']['image'] = ['1', 0]
        cases[label] = graph
    cases['image_video'] = {
        '1': image,
        '2': node('Comfyui-Kling-Wrapper Kling 4.5 Image2Video', first_frame=['1', 0], prompt=prompt,
                  resolution='480p', duration='3', prompt_mode='director', watermark=False),
        '3': node('Comfyui-Kling-Wrapper Preview Video', video_url=['2', 0])}
    for label, use_image in [('video_image_video', True), ('video_video', False)]:
        graph = {'1': deepcopy(video),
                 '2': node('HappyWan Preview Reference To Video', prompt=prompt, reference_task_type='reference',
                           resolution='720P', ratio='9:16', model='happywan', duration=2, audio=False,
                           return_last_frame=False, video_01=['1', 0]),
                 '3': node('Wan 3.0 API Preview Video', video_url=['2', 0])}
        if use_image:
            graph['4'] = deepcopy(image)
            graph['2']['inputs']['image_01'] = ['4', 0]
        cases[label] = graph
    return cases
