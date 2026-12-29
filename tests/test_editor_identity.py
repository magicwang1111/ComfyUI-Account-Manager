import json
import time
import pyotp
import pytest
from monitor.editor_identity import editor_record
from monitor.security import Denied, enrollment
from monitor.security.admin import action
from monitor.security.device_registration import request_device, collect
from test_device_registration import device, issuer
from test_passkey import lab


def test_editor_must_use_same_administrator_and_mfa(tmp_path, monkeypatch):
    store, users, ctx = lab(tmp_path)
    path = tmp_path / 'users.json'
    accounts = users.load_users()
    accounts['u']['admin'] = True
    path.write_text(json.dumps(accounts))
    original = path.read_bytes()
    ctx.update(port=9445, device_registration=True)
    _, body = device()
    body['username'] = 'alice'
    with pytest.raises(Denied):
        request_device(store, accounts, ctx, body)
    monkeypatch.setenv('AM_114_EDITOR_ADMIN','alice')
    with pytest.raises(Denied):
        request_device(store, accounts, ctx, body)
    otp = pyotp.TOTP(pyotp.random_base32())
    now = time.time()
    with store.db(True) as db:
        db.execute('INSERT INTO factors VALUES (?,?,?,?,?)', ('u',store.seal('u',otp.secret),now-1,now-1,-1))
        db.execute("INSERT INTO sessions(id,uid,admin,until) VALUES('monitor','u',1,?)",(now+300,))
        recovery = store.recovery_codes(db,'u')[0]
    rid = request_device(store, accounts, ctx, body)['id']
    review = dict(ctx,port=8191)
    with store.db(True) as db, pytest.raises(Denied):
        enrollment.decide(store, db, review, 'u', rid, 'passkey_approve')
    assert action(store,accounts,review,'u','monitor',dict(action='passkey_approve',id=rid,otp=otp.at(now-30)))['ok']
    collect(store,ctx,body,*issuer())
    with store.db() as db:
        uid, cert = db.execute('SELECT uid,cert FROM enrollments').fetchone()
    assert uid == 'editor:u'
    uid, record = editor_record(store,users,uid)
    assert not record['admin'] and 'password' not in record
    login = dict(ctx, port=443, certificate=cert, registered_device=True, device_review_only=True,
                 origin='https://172.16.4.114')
    def issue(token='',code=''):
        return store.issue(login,uid,record,{},'Windows','editor-sid',120,'device:'+rid+':'+login['origin'],
                           token,code,False,device_users=users)
    req = issue()
    assert req['stage']=='verify' and 'secret' not in req
    assert issue(req['challenge'], recovery)['status']==403
    result = issue(req['challenge'], otp.at(now))
    cookies={result['key']:result['credential']}
    store.validate(login,uid,False,cookies,'editor-sid',record=record)
    assert path.read_bytes()==original
    with store.db(True) as db:
        assert db.execute('SELECT count(*) FROM factors').fetchone()[0]==1
        assert db.execute('SELECT count(*) FROM recovery').fetchone()[0]==10
        assert db.execute("SELECT admin FROM sessions WHERE id='monitor'").fetchone()[0]==1
        assert db.execute("SELECT admin FROM sessions WHERE id='editor-sid'").fetchone()[0]==0
        assert not store.verify(db,'u',otp.at(now),ctx)
        db.execute("DELETE FROM factors WHERE uid='u'")
    with pytest.raises(Denied):
        editor_record(store,users,uid)
    with pytest.raises(Denied):
        issue()
