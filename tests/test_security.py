import pytest
from aiohttp.test_utils import make_mocked_request
from monitor.security import Store, Denied, source


def test_peer():
    req = make_mocked_request('GET','/',headers={'X-Forwarded-For':'192.0.2.1, 192.0.2.2'})
    req.transport.get_extra_info.side_effect = lambda key: ('::ffff:127.0.0.1',1)
    assert source(req)==('127.0.0.1','127.0.0.1',False)
    assert source(req,['127.0.0.1'])==('127.0.0.1','192.0.2.2',True)


ctx=dict(ip='127.0.0.1',peer='127.0.0.1',port=8180)


def test_shared(tmp_path):
    for i in range(4):
        store=Store(tmp_path/'users')
        store.outcome(store.attempt(dict(ctx,port=8180+i),str(i)),'failure')
    with pytest.raises(Denied,match='multi_account'):
        store.attempt(ctx,'next')
    with pytest.raises(Denied,match='login_cooldown'):
        Store(tmp_path/'users').attempt(ctx,'next')
    store.file.rename(tmp_path/'offline')
    with pytest.raises(OSError):
        Store(tmp_path/'users').initialize()



def test_approval(tmp_path):
    store=Store(tmp_path/'users')
    with store.db(True) as db:
        db.execute('INSERT INTO policy VALUES(?,?,1)',('', '{"mode":"enforce"}'))
    def login(cookies):
        return store.issue(ctx,'u','name',False,cookies,'Windows Chrome/1','session',3600)
    r=login({})
    assert r['pending']
    with store.db(True) as db:
        store.decide(db,'admin',r['id'],'approve')
    old={r['key']:r['credential']}
    new=login(old)
    cookies={new['key']:new['credential']}
    assert cookies!=old
    with pytest.raises(Denied):
        store.validate(ctx,'u',False,old,'session')
    for port in range(8180,8188):
        Store(tmp_path/'users').validate(dict(ctx,port=port),'u',False,cookies,'session')
    with store.db(True) as db:
        store.decide(db,'admin',r['id'],'revoke')
    with pytest.raises(Denied):
        store.validate(ctx,'u',False,cookies,'session')


def test_budget_race(tmp_path):
    import concurrent.futures
    store=Store(tmp_path/'users')
    with store.db(True) as db:
        db.execute('INSERT INTO policy VALUES(?,?,1)',('', '{"mode":"enforce","day_fen":100,"prices":{"video":60}}'))
    def reserve(i):
        try:
            store.reserve(dict(call_id=str(i),owner_id='u',prompt_id='p',provider='video'))
            return 1
        except Denied:
            return 0
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(reserve,range(8)))==1
    with store.db(True) as db:
        db.execute('UPDATE policy SET body=?',('{"pause_paid":true}',))
        key=db.execute('SELECT id FROM spending').fetchone()[0]
    store.settled(key)
    assert not reserve(10)
