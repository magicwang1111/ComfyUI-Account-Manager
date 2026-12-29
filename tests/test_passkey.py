import time

import pytest
from monitor.security import Denied, enrollment
from monitor.security.admin import action
from test_security_http import Users, prepare


def lab(tmp_path):
    path, _, store, _ = prepare(tmp_path)
    ctx = dict(certificate='a'*64, asset='WIN-1', ip='127.0.0.1', peer='127.0.0.2',
               port=8180, origin='https://localhost:9180', secure=True, inventory={'a'*64:'WIN-1'})
    return store, Users(path), ctx


def test_registration_is_one_time_and_bound_to_origin(tmp_path):
    from monitor.security import passkeys
    store, users, ctx = lab(tmp_path)
    rid = enrollment.apply(store,users,ctx,'worker','Staff')
    with pytest.raises(Denied):
        passkeys.begin(store,ctx,'register')
    with store.db(True) as db:
        enrollment.decide(store,db,ctx,'admin',rid,'passkey_approve')
    result = passkeys.begin(store,ctx,'register')
    assert result['options']['authenticatorSelection']['userVerification'] == 'required'
    for invalid in (dict(ctx,origin='https://localhost:9181'),dict(ctx,certificate='b'*64)):
        with pytest.raises(Denied):
            passkeys.complete(store,users,invalid,'register',result['ticket'],{})
    with pytest.raises(Denied,match='invalid_passkey'):
        passkeys.complete(store,users,ctx,'register',result['ticket'],{})
    with pytest.raises(Denied,match='challenge_expired'):
        passkeys.complete(store,users,ctx,'register',result['ticket'],{})
    assert not users.get_user('worker')[0]


def test_passkey_requires_google_even_with_remembered_browser(tmp_path):
    import pyotp
    store, users, ctx = lab(tmp_path)
    rid = enrollment.apply(store,users,ctx,'worker','Staff')
    with store.db(True) as db:
        uid = db.execute('SELECT uid FROM enrollments').fetchone()[0]
        db.execute("UPDATE enrollments SET state='active'")
    users.add_passkey_user(uid,'worker')
    record = users.get_user('worker')[1]
    purpose = f"passkey:{rid}:{ctx['origin']}"
    def issue(token='',code='',cookies=None):
        return store.issue(ctx,uid,record,cookies or {},'Edge','session',600,purpose,token,code,True)
    initial = issue()
    assert initial['stage'] == 'bind'
    result = issue(initial['challenge'],pyotp.TOTP(initial['secret']).now())
    cookies = {result['key']:result['credential']}
    assert issue(cookies=cookies)['stage'] == 'verify'
    store.validate(ctx,uid,False,cookies,'session',False,record)
    with pytest.raises(Denied):
        store.validate(dict(ctx,certificate='b'*64),uid,False,cookies,'session',False,record)
    with store.db(True) as db:
        enrollment.decide(store,db,ctx,'admin',rid,'passkey_reset')
    with pytest.raises(Denied):
        store.validate(ctx,uid,False,cookies,'session',False,record)
    rid = enrollment.apply(store,users,ctx,'worker','Staff')
    with store.db(True) as db:
        with pytest.raises(Denied,match='second_reviewer_required'):
            enrollment.decide(store,db,ctx,'admin',rid,'passkey_approve')
        enrollment.decide(store,db,ctx,'reviewer',rid,'passkey_approve')
        assert db.execute('SELECT uid FROM enrollments WHERE id=?',(rid,)).fetchone()[0] == uid
        assert db.execute('SELECT secret FROM factors WHERE uid=?',(uid,)).fetchone()[0]


def test_cancel_before_binding(tmp_path):
    from monitor.security import passkeys
    store, users, ctx = lab(tmp_path)
    rid = enrollment.apply(store,users,ctx,'worker','Staff')
    with store.db(True) as db:
        enrollment.decide(store,db,ctx,'admin',rid,'passkey_approve')
    ticket = passkeys.begin(store,ctx,'register')['ticket']
    with store.db(True) as db:
        enrollment.decide(store,db,ctx,'admin',rid,'passkey_reject')
        assert not db.execute('SELECT 1 FROM ceremonies WHERE id=?',(ticket,)).fetchone()
    with pytest.raises(Denied,match='approval_required'):
        passkeys.complete(store,users,ctx,'register',ticket,{})
    assert not users.get_user('worker')[0]


def test_approval(tmp_path,monkeypatch):
    store, users, ctx = lab(tmp_path)
    with pytest.raises(Denied):
        enrollment.apply(store, users, ctx, 'Alice','Alice')
    rid = enrollment.apply(store,users,ctx,'worker','Staff')
    assert enrollment.apply(store,users,ctx,'worker','Staff') == rid
    assert not users.get_user('worker')[0]
    with pytest.raises(Denied):
        enrollment.apply(store, users, dict(ctx,certificate='b'*64), 'worker','Staff')
    with store.db(True) as db:
        db.execute("INSERT INTO sessions(id,uid,admin,until) VALUES('sid','admin',1,?)",(time.time()+300,))
    data = dict(action='passkey_approve',id=rid)
    assert action(store,{},ctx,'admin','sid',data)['status'] == 403
    assert enrollment.listing(store)[0]['state'] == 'pending'
    monkeypatch.setattr(store,'verify',lambda *a:True)
    assert action(store,{},ctx,'admin','sid',data)['ok']
    assert enrollment.listing(store)[0]['state'] == 'approved'
    with pytest.raises(Denied):
        action(store,{},ctx,'admin','sid',data)
    with store.db(True) as db:
        db.execute('UPDATE enrollments SET until=0')
    assert enrollment.listing(store)[0]['state'] == 'expired'
    rid = enrollment.apply(store,users,ctx,'worker','Staff')
    action(store,{},ctx,'admin','sid',dict(action='passkey_reject',id=rid))
    assert enrollment.listing(store)[0]['state'] == 'rejected'


def test_single_admin_rebind_requires_original_employee_factor(tmp_path):
    import pyotp
    from monitor.security import passkeys
    store,users,old = lab(tmp_path)
    ctx = dict(old,asset='MAC-2',certificate='b'*64,inventory={'b'*64:'MAC-2'})
    rid = enrollment.apply(store,users,old,'worker','Staff')
    employee,admin = [pyotp.TOTP(pyotp.random_base32()) for _ in range(2)]
    with store.db(True) as db:
        uid = db.execute('SELECT uid FROM enrollments').fetchone()[0]
        db.execute("UPDATE enrollments SET state='active'")
        db.execute("INSERT INTO sessions(id,uid,admin,until) VALUES('sid','owner',1,?)",(time.time()+300,))
        for user,otp in [(uid,employee),('owner',admin)]:
            db.execute('INSERT INTO factors VALUES(?,?,?,?,-1)',(user,store.seal(user,otp.secret),time.time(),time.time()))
    users.add_passkey_user(uid,'worker')
    accounts = {'owner':{'admin':True},uid:{'admin':False}}
    assert action(store,accounts,old,'owner','sid',dict(action='passkey_reset',id=rid,otp=admin.now()))['ok']
    new = enrollment.apply(store,users,ctx,'worker','Staff')
    data = dict(action='passkey_approve',id=new,otp=admin.at(time.time()+30),single_admin=True)
    with pytest.raises(Denied,match='second_reviewer_required'):
        action(store,dict(accounts,other={'admin':True}),ctx,'owner','sid',data)
    assert action(store,accounts,ctx,'owner','sid',data)['ok']
    assert passkeys.status(store,ctx)['confirm_mfa']
    for value in (None,'recovery-code'):
        with pytest.raises(Denied,match='original_mfa_required'):
            passkeys.begin(store,ctx,'register',value)
    assert passkeys.begin(store,ctx,'register','xxxxxx')['status'] == 403
    with store.db() as db:
        assert not db.execute('SELECT 1 FROM ceremonies').fetchone()
        assert db.execute('SELECT failures FROM cooling WHERE uid=?',(uid,)).fetchone()[0] == 1
    code = employee.now()
    assert passkeys.begin(store,ctx,'register',code)['ticket']
    assert passkeys.begin(store,ctx,'register',code)['status'] == 403
    with store.db(True) as db:
        db.execute('DELETE FROM factors WHERE uid=?',(uid,))
    with pytest.raises(Denied,match='original_mfa_required'):
        passkeys.begin(store,ctx,'register',code)
