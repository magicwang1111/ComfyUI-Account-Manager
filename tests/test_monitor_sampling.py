import copy
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import psutil
import pytest

from monitor.collector import Collector
from monitor.sampling import ResourceHistory


def observation(at, connection='online', state='busy', owner='A', cpu=20):
    return dict(at=at, host=dict(cpu_percent=cpu, memory_percent=50, memory_available=100,
                               memory_used=100, swap_percent=0, disks=[dict(free=500)]),
                counts=dict(queued=2, running=1, waiting=3),
                instances=[dict(port=8180, connection=connection, work_state=state,
                                owner_id=owner, identity_verified=True, cpu_percent=40, rss_bytes=100)])


def test_fixed_window_distinct_rates_and_user_occupancy(tmp_path):
    history = ResourceHistory(tmp_path / 'monitor.sqlite3', interval=5)
    start = 1700002800
    # 20 busy + 20 idle + 10 known offline + 10 unknown.
    for delta in range(0, 65, 5):
        connection = 'online' if delta < 40 else ('process_exited' if delta < 50 else 'unknown')
        state = 'busy' if delta < 20 else ('idle' if delta < 40 else 'unknown')
        history.observe(observation(start + delta, connection, state))
    report = history.series(start, start + 60, owner_id='A')
    port = report['instances'][0]
    assert port['known_seconds'] == 50
    assert port['online_seconds'] == 40
    assert port['busy_seconds'] == 20
    assert port['coverage'] == pytest.approx(50 / 60)
    assert port['online_rate'] == .8
    assert port['busy_rate'] == .5
    assert report['owner_seconds'] == 20
    assert report['buckets'][0]['running'] == 1
    assert report['buckets'][0]['waiting'] == 3


def test_split_hour_day_gap_restart_and_clock_backwards(tmp_path):
    path = tmp_path / 'monitor.sqlite3'
    history = ResourceHistory(path)
    boundary = 1700031600  # UTC and Shanghai whole-hour boundary.
    history.observe(observation(boundary - 2))
    history.observe(observation(boundary + 3))
    report = history.series(boundary - 2, boundary + 3)
    assert [b['owner_seconds'] for b in report['buckets']] == [2, 3]
    history.observe(observation(boundary + 100))
    report = history.series(boundary - 2, boundary + 100)
    assert report['owner_seconds'] == 10  # At most one interval beyond the old sample.
    history.flush()
    restarted = ResourceHistory(path)
    restarted.observe(observation(boundary + 200))
    restarted.observe(observation(boundary + 199))  # Clock reversed: no negative duration.
    assert restarted.series(boundary - 2, boundary + 201)['owner_seconds'] == 10
    restarted.observe(observation(boundary + 204))
    assert restarted.series(boundary - 2, boundary + 205)['owner_seconds'] == 15


def test_waiting_unknown_and_zero_are_not_conflated(tmp_path):
    history = ResourceHistory(tmp_path / 'monitor.sqlite3')
    start = 1700002800
    a = observation(start, state='idle')
    a['counts'] = dict(queued=0, running=0, waiting=1)
    history.observe(a)
    history.observe(observation(start + 5, connection='unknown', state='unknown', cpu=None))
    result = history.series(start, start + 5)
    assert result['owner_seconds'] == 0
    assert result['buckets'][0]['running'] == 0
    assert result['buckets'][0]['waiting'] == 1
    assert result['instances'][0]['busy_rate'] == 0
    result = history.series(start - 120, start - 60)
    assert result['owner_seconds'] is None
    assert result['buckets'][0]['cpu_percent'] is None
    assert result['buckets'][0]['coverage'] == 0


def test_clock_rollback_does_not_count_same_interval_twice(tmp_path):
    history = ResourceHistory(tmp_path / 'monitor.sqlite3')
    start = 1700002800
    for at in (start, start + 5, start, start + 5, start + 10):
        history.observe(observation(at))
    assert history.series(start, start + 10)['owner_seconds'] == 10


def test_failed_flush_replays_buffer_and_future_schema_is_rejected(tmp_path):
    path = tmp_path / 'monitor.sqlite3'
    history = ResourceHistory(path)
    start = 1700002800
    history.observe(observation(start))
    history.observe(observation(start + 5))
    with closing(sqlite3.connect(path)) as blocker:
        blocker.execute('BEGIN EXCLUSIVE')
        with pytest.raises(sqlite3.OperationalError):
            history.flush()
    history.flush()
    assert history.series(start, start + 5)['owner_seconds'] == 5
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE monitor_meta (key TEXT PRIMARY KEY,value TEXT)')
        db.execute("INSERT INTO monitor_meta VALUES ('schema_version','999')")
    with pytest.raises(ValueError):
        ResourceHistory(path)


def test_prolonged_storage_failure_has_bounded_buffer_and_real_gaps(tmp_path):
    history = ResourceHistory(tmp_path / 'monitor.sqlite3')
    history.buffer_minutes = 2
    start = 1700002800
    history.observe(observation(start))
    with patch.object(history, '_connect', side_effect=sqlite3.OperationalError('unavailable')):
        for index in range(1, 7):
            with pytest.raises(sqlite3.OperationalError):
                history.observe(observation(start + index * 60))
        assert len(history._pending['host']) == 2
        assert len(history._pending['port']) == 2
        assert len(history._pending['owner']) == 2
        assert history.dropped_intervals == 4
    history.flush()
    report = history.series(start, start + 360)
    assert report['owner_seconds'] == 10
    assert report['coverage'] == pytest.approx(10 / 360)


def test_hour_rollup_idempotent_retention_and_partial_hour(tmp_path):
    history = ResourceHistory(tmp_path / 'monitor.sqlite3', minute_days=1, hour_days=3)
    start = 1700002800
    for at in range(start, start + 125, 5):
        history.observe(observation(at))
    before = history.series(start, start + 3600)
    history.cleanup(start + 86400 + 3600)
    history.cleanup(start + 86400 + 3600)
    after = history.series(start, start + 3600)
    assert before['owner_seconds'] == after['owner_seconds'] == 120
    assert before['buckets'][0]['cpu_percent'] == after['buckets'][0]['cpu_percent'] == 20
    partial = history.series(start + 60, start + 3600)
    assert partial['precision_limited']
    assert partial['owner_seconds'] is None
    with closing(sqlite3.connect(history.path)) as db:
        assert db.execute('SELECT count(*) FROM port_minute').fetchone()[0] == 0
        assert db.execute('SELECT sum(busy_seconds) FROM port_hour').fetchone()[0] == 120
    history.cleanup(start + 4 * 86400)
    assert history.series(start, start + 3600)['coverage'] == 0


def test_unknown_identity_never_attributes_user(tmp_path):
    history = ResourceHistory(tmp_path / 'monitor.sqlite3')
    a = observation(1700002800)
    a['instances'][0]['identity_verified'] = False
    history.observe(a)
    history.observe(observation(a['at'] + 5))
    result = history.series(a['at'], a['at'] + 5)
    assert result['owner_seconds'] is None
    assert result['instances'][0]['busy_rate'] is None
    assert result['instances'][0]['determinate_seconds'] == 0


def test_online_unknown_work_has_null_occupancy_but_confirmed_offline_has_zero(tmp_path):
    history = ResourceHistory(tmp_path / 'monitor.sqlite3')
    start = 1700002800
    history.observe(observation(start, connection='online', state='unknown'))
    history.observe(observation(start + 5, connection='process_exited', state='unknown'))
    first = history.series(start, start + 5)
    assert first['owner_seconds'] is None
    assert first['instances'][0]['coverage'] == 1
    assert first['instances'][0]['online_rate'] == 1
    assert first['instances'][0]['busy_rate'] is None
    history.observe(observation(start + 10, connection='process_exited', state='unknown'))
    # A sub-minute partial query is explicitly unavailable; query the complete
    # observed minute to verify confirmed offline seconds allow a measured zero.
    result = history.series(start, start + 10)
    assert result['owner_seconds'] == 0


def test_hour_archives_crossing_local_bucket_are_not_misallocated(tmp_path):
    history = ResourceHistory(tmp_path / 'monitor.sqlite3', interval=300, minute_days=1, hour_days=3)
    start = 1700002800
    for at in range(start, start + 3601, 300):
        history.observe(observation(at))
    history.cleanup(start + 86400 + 7200)
    report = history.series(start, start + 7200, timezone='Asia/Kathmandu')
    assert report['precision_limited']
    assert report['owner_seconds'] is None
    assert all(bucket['cpu_percent'] is None for bucket in report['buckets'])


def test_completed_hour_equals_minutes_and_late_flush_invalidates_it(tmp_path):
    history = ResourceHistory(tmp_path / 'monitor.sqlite3')
    start = 1700002800
    history.observe(observation(start))
    history.observe(observation(start + 5))
    minutes = history.series(start, start + 3600)
    history.cleanup(start + 3600)
    hourly = history.series(start, start + 3600)
    assert hourly == minutes
    # A late observation must invalidate the former five-second hour atomically;
    # otherwise a query would silently keep returning stale values.
    history.observe(observation(start + 10))
    history.flush()
    with closing(sqlite3.connect(history.path)) as db:
        assert db.execute('SELECT count(*) FROM host_hour').fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM port_hour').fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM owner_hour').fetchone()[0] == 0
    assert history.series(start, start + 3600)['owner_seconds'] == 10
    history.cleanup(start + 3600)
    assert history.series(start, start + 3600)['owner_seconds'] == 10


def test_variable_length_local_days_keep_timezone_boundaries(tmp_path):
    zone = ZoneInfo('America/New_York')
    start = datetime(2024, 3, 10, tzinfo=zone).timestamp()
    boundary = datetime(2024, 3, 11, tzinfo=zone).timestamp()
    end = datetime(2024, 3, 12, tzinfo=zone).timestamp()
    history = ResourceHistory(tmp_path / 'monitor.sqlite3')
    for at in (start + 3600, start + 3605, boundary + 3600, boundary + 3605):
        history.observe(observation(at))
    report = history.series(start, end, grain='day', timezone='America/New_York')
    assert [b['end'] - b['start'] for b in report['buckets']] == [23 * 3600, 24 * 3600]
    assert [b['owner_seconds'] for b in report['buckets']] == [10, 5]


def test_resource_history_refuses_scheduler_database(tmp_path):
    path = tmp_path / 'scheduler.sqlite3'
    with closing(sqlite3.connect(path)) as db:
        db.execute('CREATE TABLE scheduler_jobs (prompt_id TEXT)')
    with pytest.raises(ValueError):
        ResourceHistory(path)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [('scheduler_jobs',)]


class FakeProcess:
    def __init__(self, port, created=1):
        self.port, self.created = port, created

    def cmdline(self):
        return ['python', '/srv/ComfyUI/main.py', '--port', str(self.port)]

    def create_time(self):
        return self.created

    def memory_info(self):
        return SimpleNamespace(rss=12345)

    def cpu_percent(self, interval=None):
        return 110


class FakeSystem:
    def __init__(self):
        self.processes = {port: FakeProcess(port) for port in range(8180, 8188)}
        self.memory_available = 50

    def Process(self, pid):
        result = self.processes[pid]
        if isinstance(result, Exception):
            raise result
        return result

    def cpu_percent(self, interval=None):
        return 25

    def virtual_memory(self):
        return SimpleNamespace(total=100, available=self.memory_available, percent=100-self.memory_available)

    def swap_memory(self):
        return SimpleNamespace(total=100, used=10, percent=10)

    def disk_usage(self, path):
        return SimpleNamespace(total=1000, used=500, free=500, percent=50)


class FakeSource:
    def __init__(self):
        self.data = dict(workers=[dict(port=p, pid=p, active_prompt_id=None, last_heartbeat=100)
                                 for p in range(8180, 8188)], jobs=[], draining=[],
                         counts=dict(queued=0,running=0,waiting=0))
        self.failed = False

    def snapshot(self):
        if self.failed:
            raise sqlite3.OperationalError('database is locked /private/path')
        return copy.deepcopy(self.data)


def make_collector(tmp_path):
    source, system = FakeSource(), FakeSystem()
    now = [100]
    config = SimpleNamespace(ports=list(range(8180, 8188)), interval=5,
                             heartbeat_timeout=60, disk_paths=[tmp_path], queue_warn_seconds=10,
                             running_warn_seconds=10, memory_warn_percent=10, disk_warn_gb=0,
                             demo=False)
    collector = Collector(source, config, clock=lambda: now[0], system=system)
    return collector, source, system, now


def test_eight_instances_cpu_warmup_read_failure_and_recovery(tmp_path):
    collector, source, system, now = make_collector(tmp_path)
    first = collector.sample()
    assert first['instance_counts']['idle'] == 8
    assert first['instances'][0]['cpu_percent'] is None
    assert first['host']['cpu_percent'] is None
    now[0] += 5
    second = collector.sample()
    assert second['instances'][0]['cpu_percent'] == 110
    source.failed = True
    now[0] += 5
    failed = collector.sample()
    assert failed['counts'] is None
    assert failed['instance_counts']['unknown'] == 8
    assert failed['instance_counts']['offline'] == 0
    assert failed['last_success_at'] == 105
    assert '/private/' not in str(failed)
    source.failed = False
    now[0] += 5
    assert collector.sample()['instance_counts']['idle'] == 8


def test_recovery_status_is_bounded_and_expires(tmp_path):
    collector, _, _, now = make_collector(tmp_path)
    collector.config.connection_dir = tmp_path
    path = tmp_path / "recovery-8180.json"
    path.write_text('{"port":8180,"phase":"blocked","reason":"cloud_call","at":100}')
    assert collector.sample()["instances"][0]["recovery"]["reason"] == "cloud_call"
    now[0] += 421
    assert collector.sample()["instances"][0]["recovery"] is None
    path.write_text('{"port":8180,"phase":"blocked","reason":"/private/data","at":521}')
    assert collector.sample()["instances"][0]["recovery"] is None


def test_quarantined_online_instance_is_never_shown_idle(tmp_path):
    collector, source, system, now = make_collector(tmp_path)
    collector.config.connection_dir = tmp_path
    source.data["workers"][0]["quarantine_reason"] = "dead"
    with patch("monitor.collector.worker_evidence", return_value=("dead", "epoch")):
        snapshot = collector.sample()
    row = snapshot["instances"][0]
    assert row["connection"] == "online"
    assert row["worker_thread"] == "dead"
    assert row["quarantined"] and row["work_state"] != "idle"
    assert any(a["code"] == "WORKER_8180" for a in snapshot["alerts"])


def test_truncated_source_never_means_idle_or_complete(tmp_path):
    collector, source, _, _ = make_collector(tmp_path)
    source.data['partial'] = True
    result = collector.sample()
    assert result['partial']
    assert result['instance_counts']['idle'] == 0
    assert all(row['work_state'] == 'unknown' for row in result['instances'])


def test_process_exit_stale_drain_identity_and_pid_reuse(tmp_path):
    collector, source, system, now = make_collector(tmp_path)
    collector.sample()
    system.processes[8180] = psutil.NoSuchProcess(8180)
    system.processes[8181] = FakeProcess(9999)
    system.processes[8182] = psutil.AccessDenied(8182)
    source.data['workers'][3]['last_heartbeat'] = 10
    source.data['draining'] = [8180]
    now[0] += 5
    first = collector.sample()
    now[0] += 5
    result = collector.sample()
    rows = result['instances']
    assert rows[0]['connection'] == 'process_exited'
    assert rows[0]['draining'] is True
    assert not any(a['code'] == 'INSTANCE_8180' for a in result['alerts'])
    assert rows[1]['connection'] == 'unknown'
    assert rows[2]['connection'] == 'online'
    assert rows[2]['work_state'] == 'unknown'
    assert rows[2]['cpu_percent'] is None
    assert rows[3]['connection'] == 'heartbeat_timeout'
    # Valid restarted process rewarms CPU deltas; an unrelated same PID does not.
    system.processes[8184] = FakeProcess(8184, created=109)
    source.data['workers'][4]['last_heartbeat'] = 110
    now[0] += 5
    row = collector.sample()['instances'][4]
    assert row['cpu_percent'] is None
    assert row['process_restarted']
    system.processes[8184] = FakeProcess(9999, created=114)
    now[0] += 5
    assert collector.sample()['instances'][4]['identity_verified'] is False


def test_waiting_with_retained_port_does_not_occupy_an_instance(tmp_path):
    collector, source, system, now = make_collector(tmp_path)
    waiting = dict(prompt_id='old', owner_id='A', status='waiting', worker_port=8180,
                   submitted_at=50, started_at=80, wait_round=1)
    source.data['jobs'] = [waiting]
    sample = collector.sample()
    assert sample['instance_counts']['busy'] == 0
    assert sample['active_jobs'][0]['worker_port'] == 8180
    assert sample['active_jobs'][0]['wait_round'] == 1
    source.data['workers'][0]['active_prompt_id'] = 'new'
    source.data['jobs'].append(dict(waiting, prompt_id='new', owner_id='B', status='running', wait_round=0))
    now[0] += 5
    sample = collector.sample()
    assert sample['instance_counts']['busy'] == 1
    assert sample['instances'][0]['work_state'] == 'busy'
    assert len(sample['active_jobs']) == 2


def test_suspend_resume_cross_port_observation_and_queue_threshold(tmp_path):
    collector, source, system, now = make_collector(tmp_path)
    job = dict(prompt_id='J', owner_id='A', status='running', worker_port=8180,
               submitted_at=50, started_at=80, wait_round=0)
    source.data['jobs'] = [job]
    source.data['workers'][0]['active_prompt_id'] = 'J'
    assert collector.sample()['instances'][0]['work_state'] == 'busy'
    now[0] += 5
    assert collector.sample()['instances'][0]['observed_seconds'] == 5
    job.update(status='waiting', worker_port=None, wait_round=1)
    source.data['workers'][0]['active_prompt_id'] = None
    now[0] += 5
    waiting = collector.sample()
    assert waiting['instance_counts']['busy'] == 0
    assert waiting['active_jobs'][0]['observed_seconds'] == 0
    assert waiting['active_jobs'][0]['summary'] == '等待恢复'
    job['disk_wait'] = True
    now[0] += 5
    disk_wait = collector.sample()['active_jobs'][0]
    assert disk_wait['disk_wait'] and disk_wait['summary'] == '等待磁盘空间（调度器标记）'
    job['disk_wait'] = False
    job.update(status='running', worker_port=8181)
    source.data['workers'][1]['active_prompt_id'] = 'J'
    now[0] += 5
    resumed = collector.sample()
    assert resumed['instances'][1]['observed_seconds'] == 0
    # Task/worker conflict is unknown, never idle or occupied.
    source.data['workers'][1]['active_prompt_id'] = None
    now[0] += 5
    assert collector.sample()['instances'][1]['work_state'] == 'unknown'
    job.update(status='queued', worker_port=None, started_at=None)
    now[0] += 5
    collector.sample()
    now[0] += 5
    assert any(a['code'] == 'LONG_QUEUE_J' for a in collector.sample()['alerts'])
    source.data['jobs'] = []
    now[0] += 5
    collector.sample()
    assert 'LONG_QUEUE_J' not in collector._conditions


def test_memory_threshold_two_samples_and_disk_volume_deduplication(tmp_path):
    collector, source, system, now = make_collector(tmp_path)
    collector.config.disk_paths = [tmp_path, tmp_path / '.']
    system.memory_available = 5
    assert not any(a['code'] == 'LOW_MEMORY' for a in collector.sample()['alerts'])
    now[0] += 5
    result = collector.sample()
    assert len(result['host']['disks']) == 1
    assert any(a['code'] == 'LOW_MEMORY' for a in result['alerts'])
    system.memory_available = 50
    now[0] += 5
    assert not any(a['code'] == 'LOW_MEMORY' for a in collector.sample()['alerts'])


def test_real_local_psutil_sampling(tmp_path):
    source = FakeSource()
    source.data['workers'] = []
    collector, _, _, _ = make_collector(tmp_path)
    real = Collector(source, collector.config)
    result = real.sample()
    assert len(result['instances']) == 8
    assert result['host']['memory_total'] > 0
    assert result['host']['disks'][0]['total'] > 0


def test_independent_heartbeat_reports_writer_delay_without_advertising_idle(tmp_path):
    collector, source, system, now = make_collector(tmp_path)
    collector.config.connection_dir = tmp_path
    now[0] += 230
    with patch('monitor.collector.live_pulse', return_value=True):
        data = collector.sample()
    row = data['instances'][0]
    assert row['connection'] == 'online' and row['work_state'] == 'unknown'
    assert row['heartbeat_age'] == 230
    assert any(a['code'] == 'DATABASE_BUSY_8180' for a in data['alerts'])
    assert collector.sample()['instances'][0]['connection'] == 'heartbeat_timeout'
