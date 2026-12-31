"""Compare the exported stable and candidate security stores in a network namespace only."""
from contextlib import closing
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile


def step(root, state, stage):
    sys.path.insert(0,str(root))
    from monitor.security import Store
    store=Store(state/'users.json')
    store.initialize()
    store.initialize()
    with store.db(True) as db:
        assert db.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
        if stage=='old':
            assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='employee_grants'").fetchone()
            db.execute("INSERT INTO sessions VALUES('browser','u','test',0,'','127.0.0.1','443',0,0,9999999999,0)")
            db.execute("INSERT INTO api_keys(id,uid,device,label,proof,state) VALUES('old','u','d','old','digest','active')")
            return
        assert db.execute('SELECT id FROM sessions').fetchone()[0]=='browser'
        if stage=='upgrade':
            from monitor.security.admin import write_policy
            assert not store.policy(db,'u')['employee_api']
            assert not db.execute('SELECT 1 FROM employee_grants').fetchone()
            assert db.execute('SELECT state FROM api_keys').fetchone()[0]=='active'
            write_policy(db,'u',dict(employee_api=True,program=True))
            db.execute("INSERT INTO employee_grants VALUES('new','u','a','127.0.0.1',1,'digest',NULL,1,NULL)")
            write_policy(db,'',dict(programmatic_api_enabled=False))
            return
        assert not store.policy(db,'u')['programmatic_api_enabled']
        assert not db.execute("SELECT 1 FROM api_keys WHERE state='active' OR id='new'").fetchone()
        assert db.execute('SELECT count(*) FROM employee_grants').fetchone()[0]==1
        if stage=='rollback':
            from monitor.security.admin import write_policy
            write_policy(db,'u',dict(web_view=False))
            return
        assert not store.policy(db,'u')['web_view']
    from monitor import employee_jobs as jobs, canvas_tracking
    from monitor.store import Store as Index
    path=state/'monitor.sqlite3'
    if stage=='prepare':
        Index(path)
        canvas_tracking.install(path)
        jobs.install(path)
        jobs.install(path)
        return
    identity=dict(uid='u',device='device',key='tag')
    if stage=='before':
        original=jobs.connect
        def interrupted(file):
            db=original(file)
            db.set_trace_callback(lambda sql:os._exit(72) if sql.startswith('INSERT INTO canvas_pending') else None)
            return db
        jobs.connect=interrupted
        jobs.reserve(path,identity,1,'crash',{},1)
        raise AssertionError('expected simulated crash')
    if stage=='after':
        assert not jobs.find(path)
        assert jobs.reserve(path,identity,1,'crash',{},1)[1]
        os._exit(73)
    assert stage=='verify'
    job,fresh=jobs.reserve(path,identity,1,'crash',{},1)
    assert not fresh and jobs.lookup(path,'u','crash')['state']=='processing'
    with closing(jobs.connect(path)) as db:
        assert [r[0] for r in db.execute('SELECT prompt_id FROM canvas_pending')]==[job]
        assert db.execute('PRAGMA integrity_check').fetchone()[0]=='ok'


if __name__=='__main__':
    assert [name for _,name in socket.if_nameindex()]==['lo'] and 'AM_CREDENTIALS_DIRECTORY' not in os.environ
    if len(sys.argv)==4:
        step(Path(sys.argv[1]),Path(sys.argv[2]),sys.argv[3])
    else:
        stable=Path(sys.argv[1])
        candidate=Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as state:
            for stage in ('old','upgrade','rollback','prepare','before','after','verify'):
                root=stable if stage in ('old','rollback') else candidate
                code=subprocess.run([sys.executable,'-I','-B',__file__,str(root),state,stage],timeout=30).returncode
                assert code=={'before':72,'after':73}.get(stage,0),(stage,code)
        print('PASS old/new/old/new schema, retained Web session, retired key, crash before and after request commit')
