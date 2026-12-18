"""Final failure evidence, read-only history fallback and upgrade regressions."""
import json
import sqlite3
from contextlib import closing

import pytest

from monitor.config import Config
from monitor.diagnostics import MAX_ERROR_RECORD, diagnose, safe_message
from monitor.reports import Reports
from monitor.source import Source
from monitor.store import Store, SyncEngine
from test_monitor_sync import insert_job, make_source

GEMINI = 'Gemini did not generate an image for this request.'


def event(message=GEMINI, **values):
    return {'exception_message': message, 'exception_type': 'RuntimeError',
            'node_id': '35', 'node_type': 'Gemini', **values}


@pytest.fixture
def monitor(tmp_path):
    scheduler = tmp_path / 'scheduler.sqlite3'
    make_source(scheduler)
    history = tmp_path / 'history.sqlite3'
    with closing(sqlite3.connect(history)) as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('CREATE TABLE history(prompt_id TEXT PRIMARY KEY,owner_id TEXT,data TEXT)')
        db.commit()
    source = Source(scheduler)
    store = Store(tmp_path / 'monitor.sqlite3')
    engine = SyncEngine(source, store, batch_size=2, reconcile_seconds=0)
    yield scheduler, history, source, store, engine, Reports(store)
    source.close()


def save_history(path, prompt_id, message=GEMINI, owner='A', state='error', **values):
    item = {'status': {'status_str': state, 'messages': [
        ['execution_error', event(message, timestamp=129500, prompt_id=prompt_id, **values)]]},
        'prompt': ['private-input'], 'outputs': {'private': 'private-output'}}
    with closing(sqlite3.connect(path)) as db:
        db.execute('INSERT OR REPLACE INTO history VALUES(?,?,?)', (prompt_id, owner, json.dumps(item)))
        db.commit()


@pytest.mark.parametrize('message,reason', [(GEMINI, 'gemini_no_image'), ('Never seen this ordinary error.', 'unknown'),
    ('Read timed out.\nTry again later.', 'network_timeout'), ('429 RESOURCE_EXHAUSTED', 'api_rate_limit')])
def test_preserves_classified_and_unknown_messages(message, reason):
    result = diagnose('failed', json.dumps(['execution_error', event(message)]))
    assert result['error_message'] == message
    assert result['reason_code'] == reason
    assert result['node_id'] == '35'
    assert result['exception_type'] == 'RuntimeError'
    assert result['message_state'] == 'available'


@pytest.mark.parametrize('message,secret', [
    ('Failure API_KEY=private-key', 'private-key'),
    ('Failure Authorization: Bearer private-token', 'private-token'),
    ('Failure token="private token value"', 'private token value'),
    ('Failure token="private\ntoken value"', 'token value'),
    ('Failure https://user:password@example.com/image?signature=private-signature', 'private-signature'),
    ('Failure C:\\private\\file.png', 'private'),
    ('Failure /home/private/file.png', 'private'),
    ('Failure prompt=private words\nmore private words', 'private'),
    ('Failure request_body: {"message": "private"}', 'private'),
    ('Failure <script>private</script>', 'private'),
    ('Failure {"secret": "private"}', 'private'),
    ('Failure Bearer private-token', 'private-token'),
    ('Failure secret-credential', 'secret-credential'),
])
def test_redacts_before_persistence(message, secret, monitor):
    scheduler, _, _, store, engine, reports = monitor
    insert_job(scheduler, 'p', status='failed', error=json.dumps(['execution_error', event(message,
        current_inputs={'secret': secret}, traceback=[secret])]))
    assert engine.tick(now=1000)['ok']
    serialized = json.dumps(reports.job('p', {})) + json.dumps(reports.jobs({}, {}))
    with closing(store.connect()) as db:
        serialized += '\n'.join(db.iterdump())
    assert secret not in serialized
    assert reports.job('p', {})['message_state'] in ('redacted', 'hidden')


def test_truncation_and_final_event_selection():
    message, state = safe_message('ordinary message ' * 500)
    assert len(message) <= 2048 and state == 'truncated' and '截断' in message
    result = diagnose('failed', events=[event('HTTP 429', timestamp=100), event(GEMINI, timestamp=200)])
    assert result['error_message'] == GEMINI and result['reason_code'] == 'gemini_no_image'
    result = diagnose('failed', events=[event('HTTP 429'), event(GEMINI)])
    assert result['error_message'] is None and result['message_state'] == 'conflicting'
    assert diagnose('failed', events=[event(timestamp=10**400), event(timestamp=200)])['message_state'] == 'conflicting'
    for status in ('completed', 'running', 'waiting', 'queued', 'cancelled', 'worker_lost'):
        assert diagnose(status, events=[event(GEMINI)])['error_message'] is None


def test_scheduler_error_is_authoritative_even_after_slow_history_save():
    result = diagnose('failed', json.dumps(['execution_error', event(timestamp=100000)]),
                      context={'prompt_id': 'p', 'finished_at': 130})
    assert result['error_message'] == GEMINI


@pytest.mark.parametrize('variant,expected', [('invalid', 'invalid'), ('empty', 'pending'), ('code', 'available')])
def test_history_parse_states_and_numeric_code(monitor, variant, expected):
    scheduler, history, _, _, engine, reports = monitor
    insert_job(scheduler, 'p', status='failed')
    save_history(history, 'p', message='Provider rejected the request.', error_code=429)
    if variant != 'code':
        data = '{broken' if variant == 'invalid' else json.dumps({'status': {'status_str': 'error', 'messages': ['malformed', {}, 1]}})
        with closing(sqlite3.connect(history)) as db:
            db.execute('UPDATE history SET data=?', (data,))
            db.commit()
    assert engine.tick(now=1000)['ok']
    result = reports.job('p', {})
    assert result['message_state'] == expected
    if variant == 'code':
        assert result['error_code'] == '429' and result['reason_code'] == 'api_rate_limit'


def test_history_fallback_cross_port_cache_and_success_correction(monitor):
    scheduler, history, source, store, engine, reports = monitor
    insert_job(scheduler, 'p', status='failed', error='truncated ' * 3000)
    save_history(history, 'p')
    assert engine.tick(now=1000)['ok']
    job = reports.job('p', {})
    assert job['error_message'] == GEMINI
    assert job['diagnostic_source'] == 'history.status.messages:execution_error'
    assert (job['ingress_port'], job['worker_port']) == (8180, 8181)
    assert reports.jobs({}, {})['items'][0]['error_preview'] == GEMINI
    assert 'error_message' not in reports.jobs({}, {})['items'][0]
    with closing(source._history.connect()) as db:
        db.execute('PRAGMA query_only=OFF')
        with pytest.raises(sqlite3.OperationalError):
            db.execute('DELETE FROM history')
    with closing(sqlite3.connect(history)) as db:
        db.execute('DELETE FROM history')
        db.commit()
    assert engine.tick(now=1040)['ok']
    assert Reports(Store(store.path)).job('p', {})['error_message'] == GEMINI
    with closing(sqlite3.connect(scheduler)) as db:
        db.execute("UPDATE scheduler_jobs SET status='completed' WHERE prompt_id='p'")
        db.commit()
    assert engine.tick(now=1080)['ok']
    assert reports.job('p', {})['error_message'] is None
    assert reports.job('p', {})['node_id'] is None


@pytest.mark.parametrize('variant', ['owner', 'time', 'success', 'placeholder', 'prompt'])
def test_rejects_unconfirmed_history_attempt(monitor, variant):
    scheduler, history, _, _, engine, reports = monitor
    insert_job(scheduler, 'p', status='failed', wait_round=3)
    save_history(history, 'p', owner='wrong' if variant == 'owner' else 'A',
                 state='success' if variant == 'success' else 'error',
                 node_type='APIRecovery' if variant == 'placeholder' else 'Gemini')
    if variant in ('time', 'prompt'):
        key, value = ('timestamp', 100000) if variant == 'time' else ('prompt_id', 'another-task')
        with closing(sqlite3.connect(history)) as db:
            db.execute("UPDATE history SET data=json_set(data,?,?)", ('$.status.messages[0][1].' + key, value))
            db.commit()
    assert engine.tick(now=1000)['ok']
    result = reports.job('p', {})
    assert result['error_message'] is None and result['message_state'] == 'conflicting'


def test_upgrade_backfill_is_independent_restartable_and_bounded(monitor):
    scheduler, history, source, store, engine, reports = monitor
    for number in range(5):
        insert_job(scheduler, str(number), status='failed')
    for now in range(1000, 1005):
        engine.tick(now=now)
    assert reports.jobs({}, {})['total'] == 5
    # Simulate the pre-upgrade monitor schema after the import cursor completed.
    with closing(store.connect()) as db:
        db.execute('DROP INDEX jobs_diagnostic_backfill')
        db.execute('DROP INDEX jobs_message_state')
        for column in ('error_message', 'message_state', 'exception_type', 'diagnostic_attempts', 'diagnostic_checked_at'):
            db.execute('ALTER TABLE jobs DROP COLUMN ' + column)
        db.commit()
    store = Store(store.path)
    Store(store.path)  # Repeat migration is harmless.
    for number in range(5):
        save_history(history, str(number))
    engine = SyncEngine(source, store, batch_size=2, reconcile_seconds=99999)
    assert engine.tick(now=2000)['ok']
    recovered = [r for r in reports.jobs({}, {})['items'] if r['error_preview']]
    assert len(recovered) == 2
    engine = SyncEngine(source, Store(store.path), batch_size=2, reconcile_seconds=99999)
    for now in range(2001, 2004):
        assert engine.tick(now=now)['ok']
    assert all(r['error_preview'] == GEMINI for r in reports.jobs({}, {})['items'])


def test_late_history_retry_and_missing_state(monitor):
    scheduler, history, _, _, engine, reports = monitor
    insert_job(scheduler, 'late', status='failed')
    insert_job(scheduler, 'missing', status='failed')
    engine.tick(now=1000)
    assert reports.job('late', {})['message_state'] == 'pending'
    save_history(history, 'late')
    engine.tick(now=1010)
    assert reports.job('late', {})['error_message'] is None
    engine.tick(now=1030)
    assert reports.job('late', {})['error_message'] == GEMINI
    engine.tick(now=1060)
    missing = reports.job('missing', {})
    assert missing['message_state'] == 'missing' and missing['diagnostic_attempts'] == 3
    engine.tick(now=1100)
    assert reports.job('missing', {})['diagnostic_attempts'] == 3


def test_unavailable_history_does_not_exhaust_missing_record_retries(monitor):
    scheduler, history, source, _, engine, reports = monitor
    insert_job(scheduler, 'late', status='failed')
    source.history_path = history.with_name('temporarily-unavailable.sqlite3')
    for now in (1000, 1040, 1080, 1120):
        assert engine.tick(now=now)['ok']
    assert reports.job('late', {})['message_state'] == 'unavailable'
    assert reports.job('late', {})['diagnostic_attempts'] == 0
    assert not source.history_path.exists()
    source.close()
    source.history_path = history
    save_history(history, 'late')
    assert engine.tick(now=1160)['ok']
    assert reports.job('late', {})['error_message'] == GEMINI


def test_history_is_protected_from_monitor_writes(tmp_path):
    history = tmp_path / 'history.sqlite3'
    with pytest.raises(ValueError):
        Config(tmp_path/'scheduler.sqlite3', tmp_path/'users', history).validate()
    for suffix in ('-wal', '-shm', '-journal'):
        with pytest.raises(ValueError):
            Config(tmp_path/'scheduler.sqlite3', tmp_path/'users', tmp_path/('history.sqlite3' + suffix)).validate()


def test_large_scheduler_record_without_history_restores_short_exception(monitor):
    scheduler, _, _, store, engine, reports = monitor
    message = 'Each reference video must be between 2 and 15 seconds.'
    raw = repr(('execution_error', event(message, node_id='154', exception_type='ValueError',
        node_type='Wan 3.0 API Reference To Video', current_inputs={'video': 'private-input-' * 4500})))
    assert 16384 < len(raw) < MAX_ERROR_RECORD
    insert_job(scheduler, 'large', status='failed', error=raw)
    assert engine.tick(now=1000)['ok']
    result = reports.job('large', {})
    assert result['error_message'] == message and result['node_id'] == '154'
    assert result['exception_type'] == 'ValueError'
    with closing(store.connect()) as db:
        assert 'private-input' not in '\n'.join(db.iterdump())
        # Simulate an exhausted record from the earlier parser.
        db.execute("UPDATE jobs SET error_message=NULL,message_state='missing',diagnostic_attempts=3 WHERE prompt_id='large'")
        db.execute("DELETE FROM monitor_meta WHERE key='error_record_version'")
        db.commit()
    Store(store.path)
    with closing(store.connect()) as db:
        assert db.execute("SELECT diagnostic_attempts FROM jobs WHERE prompt_id='large'").fetchone()[0] == 0
    engine.reconcile_seconds = 999999
    assert engine.tick(now=1040)['ok']
    assert reports.job('large', {})['error_message'] == message
    Store(store.path)
    with closing(store.connect()) as db:
        assert db.execute("SELECT diagnostic_attempts FROM jobs WHERE prompt_id='large'").fetchone()[0] == 1


def test_oversized_record_is_not_reported_as_missing_and_message_limit_stays(monitor):
    scheduler, _, _, _, engine, reports = monitor
    raw = repr(('execution_error', event(current_inputs={'video': 'x' * MAX_ERROR_RECORD})))
    insert_job(scheduler, 'oversized', status='failed', error=raw)
    assert engine.tick(now=1000)['ok']
    result = reports.job('oversized', {})
    assert result['error_message'] is None and result['message_state'] == 'oversized'
    assert safe_message('word ' * 4000)[1] == 'hidden'


def test_response_truncations_across_pages(monitor):
    scheduler, _, _, _, engine, reports = monitor
    old = ("API request failed for POST /gemini/v1beta/models/gemini-nano-banana-3:generateContent: "
           "peer closed connection without sending complete message body (received 4843461 bytes, expected 4859845)")
    for i, message in enumerate([old, "Incomplete API response model=gemini-nano-banana-3 HTTP 200 received 2 bytes, expected 9, missing 7.",
                                 "Incomplete API response model=private-model HTTP 200", "Read timed out."]):
        insert_job(scheduler, str(i), status="failed", worker_port=8181 if i < 2 else 8186,
                   submitted_at=90+i, error=json.dumps(["execution_error", event(message)]))
    for i in range(4):
        engine.tick(200+i)
    params = {"reason_code": "response_truncated", "limit": 1}
    result = reports.jobs(params, {})
    assert result["total"] == 3
    assert result["truncations"] == [dict(response_model="gemini-nano-banana-3", worker_port=8181, failures=2),
                                      dict(response_model=None, worker_port=8186, failures=1)]
    assert reports.jobs(dict(params, cursor=result["next_cursor"]), {})["truncations"] == result["truncations"]
    assert reports.jobs(dict(params, worker_port=8181, **{"from": 91}), {})["truncations"][0]["failures"] == 1
