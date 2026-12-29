from datetime import datetime, timezone
from deploy.provider_connectivity import happywan_match


def test_window_never_identifies_ambiguous_jobs():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    now = int(start.timestamp() * 1000)
    row = dict(model_name='happywan', gmt_create=now+1000, task_id='private', status='RUNNING')
    before = dict(row, gmt_create=now-1)
    later = dict(row, gmt_create=now+90000)
    def match(*rows, pages=1):
        return happywan_match(dict(total_page=pages, data=list(rows)), start)
    assert match(row) == ('2026-01-01T00:00:01+00:00', 'RUNNING')
    assert match(later, row, before, pages=3) == match(row)
    assert match(dict(row, status='private'))[1] == 'UNKNOWN'
    for rows in [(), (row, row), (before, later), (dict(row, model_name='other'),),
                 (dict(row, task_id='private/file'),), (dict(row, gmt_create='bad'),)]:
        assert match(*rows) is None
    assert match(row, pages=2) is None
    assert match(before, row, pages=2) is None
