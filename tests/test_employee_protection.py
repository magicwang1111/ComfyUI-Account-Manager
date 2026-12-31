"""114 staff ingress must not compete with the canvas as an ordinary web order."""
from contextlib import closing
import os
import time
import uuid

from deploy import pool_dispatch as pool
from test_pool_dispatch import scheduler


def add(store, owner, api=True):
    job = str(uuid.uuid4())
    pool.admit(store, job, owner, 1, False, 'api' if api else 'web')
    return job


def workers(store):
    ready = {p:dict(pid=os.getpid(), epoch=uuid.uuid4().hex, started=time.time()) for p in pool.PORTS}
    for p, state in ready.items():
        pool.enroll(store, p, state)
    return ready


def test_web_first_even_if_employee_request_arrived_first(tmp_path):
    store = scheduler.SchedulerStore(tmp_path/'jobs.db')
    ready = workers(store)
    api = add(store, 'alice')
    web = add(store, 'bob', False)
    assert pool.next_job(store, ready, 0)[1] == web
    with closing(store._connect()) as db:
        assert db.execute('SELECT prompt_id FROM scheduler_direct').fetchall()[0][0] == api
