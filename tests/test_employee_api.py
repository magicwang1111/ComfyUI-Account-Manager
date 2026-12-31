from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import time

from cryptography.fernet import Fernet
from multidict import CIMultiDict
import pyotp
import pytest

from monitor.security import Denied, Store, employee as api
from monitor.security.admin import write_policy, report


@pytest.fixture
def staff(tmp_path):
    store = Store(tmp_path/'users.json')
    store.provision()
    store.initialize()
    user = dict(username='test', admin=False, passkey_only=True)
    auth = SimpleNamespace(store=store, users_db=SimpleNamespace(get_user=lambda user_id: ('u',user)),
                           pickup=Fernet(Fernet.generate_key()), user=user)
    otp = pyotp.TOTP(pyotp.random_base32())
    with store.db(True) as db:
        db.execute("INSERT INTO sessions VALUES('s','u','test',0,'','127.0.0.1','443',0,0,?,0)", (time.time()+3600,))
        db.execute("INSERT INTO factors VALUES('u',?,1,1,0)", (store.seal('u',otp.secret),))
        for cert in ('a','b'):
            db.execute("INSERT INTO enrollments(id,uid,username,cert,state) VALUES(?, 'u',?,?, 'active')",
                       (cert,'test' if cert=='a' else 'other',cert*64))
            db.execute('INSERT INTO device_requests(id,expires) VALUES(?,?)',(cert,time.time()+600))
        write_policy(db, '', dict(programmatic_api_enabled=True, employee_submit=True))
        write_policy(db, 'u', dict(employee_api=True, program=True))
    ctx = dict(peer='127.0.0.1',ip='127.0.0.1',certificate='a'*64,secure=True,port=443)
    return auth, ctx, otp


def activate(auth, ctx, otp):
    api.portal(auth, ctx, 's', 'u', 'apply', otp.now())
    token = api.pickup(auth,ctx)['credential']
    assert api.pickup(auth,ctx)['credential']==token
    headers = CIMultiDict(Authorization='Bearer '+token)
    assert api.authorize(auth,ctx,headers,'me')[0]['eligible']
    with pytest.raises(Denied):
        api.pickup(auth,ctx)
    return headers


def test_lifecycle(staff):
    auth,ctx,otp = staff
    with auth.store.db(True) as db:
        write_policy(db,'u',dict(employee_api=False))
    with pytest.raises(Denied,match='ineligible'):
        api.portal(auth,ctx,'s','u','apply',otp.now())
    with auth.store.db(True) as db:
        write_policy(db,'u',dict(employee_api=True))
    for code in ('','12345'):
        assert api.portal(auth,ctx,'s','u','apply',code)['error']=='invalid_otp'
    with auth.store.db() as db:
        assert not api.current(db,'u') and db.execute('select failures from cooling').fetchone()[0]==2
    with ThreadPoolExecutor(8) as pool:
        assert all(x=={'state':'pending'} for x in pool.map(lambda _:api.portal(auth,ctx,'s','u','apply',otp.now()),range(20)))
    headers = activate(*staff)
    assert headers['Authorization'][7:] not in str(report(auth.store,{}))
    with auth.store.db(True) as db:
        assert db.execute('select count(*) from employee_grants').fetchone()[0]==1
        assert not db.execute('select 1 from api_keys').fetchone()
        db.execute('delete from sessions')
        db.execute('update employee_grants set issued=1')
        write_policy(db,'',dict(pause_api_submit=True))
    auth.store.initialize()
    assert api.authorize(auth,ctx,headers,'history')[0]['submit'] is False
    with pytest.raises(Denied,match='paused'):
        api.authorize(auth,ctx,headers,'submit')
    auth.user['disabled']=True
    with pytest.raises(Denied,match='restricted'):
        api.authorize(auth,ctx,headers,'me')
    auth.user['disabled']=False
    with auth.store.db(True) as db:
        write_policy(db,'u',dict(employee_api=False))
        write_policy(db,'u',dict(employee_api=True))
    with pytest.raises(Denied,match='revoked'):
        api.authorize(auth,ctx,headers,'me')


def test_binding(staff):
    auth,ctx,otp = staff
    headers = activate(*staff)
    moved = dict(ctx,peer='127.0.0.2',ip='127.0.0.2')
    for scope in ('me','upload','history','submit','view','nodes'):
        with pytest.raises(Denied,match='ip_denied'):
            api.authorize(auth,moved,headers,scope)
        for invalid in (dict(ctx,peer=None),dict(ctx,certificate=''),dict(ctx,certificate='b'*64)):
            with pytest.raises(Denied):
                api.authorize(auth,invalid,headers,scope)
    assert api.authorize(auth,ctx,headers,'me')
    api.portal(auth,ctx,'s','u','revoke')
    with pytest.raises(Denied,match='ip_denied'):
        api.portal(auth,moved,'s','u','apply',otp.now())
    assert api.portal(auth,ctx,'s','u','apply',otp.now())['error']=='invalid_otp'
    with auth.store.db(True) as db:
        api.revoke(db,'u',reset=True)
    with pytest.raises(Denied,match='revoked'):
        api.authorize(auth,ctx,headers,'me')


def test_registration_revoked(staff):
    auth,ctx,_ = staff
    headers = activate(*staff)
    with auth.store.db(True) as db:
        db.execute("UPDATE enrollments SET state='reset' WHERE id='a'")
        assert api.current(db,'u') is None
    with pytest.raises(Denied):
        api.authorize(auth,ctx,headers,'me')
