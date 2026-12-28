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

