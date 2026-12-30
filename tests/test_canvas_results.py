import asyncio
from copy import deepcopy
from urllib.parse import urlencode
from unittest.mock import AsyncMock, MagicMock

from monitor import canvas_media as media

JOB = '12345678-1234-1234-1234-123456789abc'
FILE = dict(type='output', subfolder=JOB.replace('-', '') + '/video_abcdef12', filename='clip.mp4')
URL = '/api/view?' + urlencode(FILE)


def detail():
    return dict(id=JOB, status='completed', preview_output=dict(type='input'), outputs={
        '2': dict(images=[dict(type='input', filename='source.mp4')]),
        '5': dict(video_url=[URL])})


def test_video_projection_is_idempotent_and_preserves_widget():
    job = detail()
    for _ in range(2):
        media.project_job(job)
        assert job['outputs']['2']['images'] == []
        assert job['outputs']['5'] == dict(video_url=[URL], video=[FILE])
        assert job['preview_output'] == dict(FILE, nodeId='5', mediaType='video')
        assert job['outputs_count'] == job['previewable_outputs_count'] == 1
    history = {JOB: detail()}
    asyncio.run(media.project_results(None, 'a', '/api/history', history))
    assert history[JOB]['outputs']['2']['images']
    assert history[JOB]['outputs']['5']['video'] == [FILE]


def test_local_job_only():
    for link in ('https://host' + URL, URL + '&type=output', URL.replace('output', 'input'),
                 URL.replace('clip', '..%2Fclip'), URL.replace('12345678', '87654321'), URL+'#x'):
        job = detail()
        job['outputs']['5']['video_url'] = [link]
        original = deepcopy(job)
        assert not media.project_job(job)
        assert job == original


def test_summary_cache_scoped_and_no_workflow_in_list():
    media._summaries.clear()
    session = MagicMock()
    response = session.get.return_value.__aenter__.return_value
    response.status = 200
    response.json = AsyncMock(side_effect=detail)
    for workspace in ('a', 'a', 'b'):
        data = {'jobs': [dict(id=JOB, status='completed')]}
        asyncio.run(media.project_results(session, workspace, '/api/jobs', data))
        assert data['jobs'][0]['preview_output']['type'] == 'output'
        assert 'outputs' not in data['jobs'][0]
    assert session.get.call_count == 2
    data = {'jobs': [dict(id=JOB, status='completed', preview_output=dict(type='output', mediaType='images'))]}
    asyncio.run(media.project_results(None, 'c', '/api/jobs', data))
    assert data['jobs'][0]['preview_output']['mediaType'] == 'images'
