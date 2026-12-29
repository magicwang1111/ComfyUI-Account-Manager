from monitor.security.admin import staff_review


class Request(dict):
    secure = True
    host = '172.16.4.114:8191'


def test_direct_review_is_opt_in_and_bound_to_https_monitor(monkeypatch):
    req = Request(security={'port':8191})
    monkeypatch.delenv('AM_DEVICE_REVIEW', raising=False)
    assert not staff_review(req, None)
    monkeypatch.setenv('AM_DEVICE_REVIEW', '114')
    assert staff_review(req, None)
    assert not staff_review(req, object())
    req.secure = False
    assert not staff_review(req, None)
    req.secure = True
    req.host = '172.16.4.114'
    assert not staff_review(req, None)
    req.host = Request.host
    req['security']['port'] = 443
    assert not staff_review(req, None)
