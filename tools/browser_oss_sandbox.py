"""Offline protocol exercise. No production credentials, buckets or network requests."""
import os
import secrets
import time
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import alibabacloud_oss_v2 as oss
from playwright.sync_api import sync_playwright


class Sandbox:
    def __init__(self):
        cfg = oss.config.load_default()
        cfg.region = 'cn-hangzhou'
        cfg.endpoint = 'https://storage.invalid'
        cfg.credentials_provider = oss.credentials.StaticCredentialsProvider('fixture', 'local-test-only')
        self.client = oss.Client(cfg)
        self.bucket = 'offline-test'
        self.pending = {}
        self.objects = {}

    def issue(self, owner, size):
        if not owner or not 0 < size <= 10 * 1024**2:
            raise ValueError('Invalid upload')
        receipt = secrets.token_urlsafe(24)
        key = f'staging/{secrets.token_hex(24)}.mp4'
        put = self.client.presign(oss.PutObjectRequest(bucket=self.bucket, key=key,
                                  content_type='video/mp4', forbid_overwrite=True), expires=timedelta(seconds=120))
        self.pending[receipt] = owner, key, size, time.monotonic() + 120
        return dict(receipt=receipt, url=put.url, headers=put.signed_headers)

    def complete(self, owner, receipt):
        # Simulated storage HEAD. A client never supplies the bucket, key, or provider URL.
        record = self.pending.get(receipt)
        if not record or record[0] != owner or time.monotonic() >= record[3]:
            raise PermissionError('Invalid receipt')
        _, key, size, _ = record
        if self.objects.get(key) != (size, 'video/mp4'):
            raise ValueError('Invalid object')
        del self.pending[receipt]
        return key


def main():
    store = Sandbox()
    payload = b'synthetic upload fixture'
    ticket = store.issue('first', len(payload))
    target = urlsplit(ticket['url'])
    assert target.hostname == 'offline-test.storage.invalid'
    assert 0 < int(parse_qs(target.query)['x-oss-expires'][0]) <= 120
    assert ticket['headers']['x-oss-forbid-overwrite'] == 'true'
    origin = 'http://127.0.0.1:8180'

    def intercept(route):
        req = route.request
        if req.url == origin + '/':
            return route.fulfill(content_type='text/html', body='<html></html>')
        if req.url != ticket['url'] or req.headers.get('origin') != origin:
            return route.abort()
        cors = {'Access-Control-Allow-Origin': origin, 'Access-Control-Allow-Methods': 'PUT',
                'Access-Control-Allow-Headers': 'Content-Type, x-oss-forbid-overwrite'}
        if req.method == 'OPTIONS':
            return route.fulfill(status=204, headers=cors)
        assert req.method == 'PUT' and req.post_data_buffer == payload
        assert 'cookie' not in req.all_headers() and 'authorization' not in req.all_headers()
        assert req.headers['x-oss-forbid-overwrite'] == 'true'
        key = target.path.lstrip('/')
        assert key not in store.objects
        store.objects[key] = (len(req.post_data_buffer), req.headers['content-type'])
        route.fulfill(status=200, headers=cors)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv('CHROME_PATH'))
        page = browser.new_page()
        page.route('**/*', intercept)
        page.goto(origin)
        receipt = page.evaluate('''async ([ticket,bytes])=>{
            const url = new URL(ticket.url);
            if (url.origin !== 'https://offline-test.storage.invalid') throw Error('Unexpected destination');
            const response = await fetch(url, {method:'PUT', headers:ticket.headers, credentials:'omit',
                redirect:'error', referrerPolicy:'no-referrer', body:new Blob([new Uint8Array(bytes)],{type:'video/mp4'})});
            if (!response.ok) throw Error('Upload failed');
            return ticket.receipt;
        }''', [ticket, list(payload)])
        browser.close()
    owner, key, size, expires = store.pending[receipt]
    for user, expected, deadline, error in [('other', size, expires, PermissionError),
                                             (owner, size, 0, PermissionError), (owner, size + 1, expires, ValueError)]:
        store.pending[receipt] = owner, key, expected, deadline
        try:
            store.complete(user, receipt)
        except error:
            continue
        raise AssertionError('Invalid completion accepted')
    store.pending[receipt] = owner, key, size, expires
    assert store.complete(owner, receipt) == key
    assert not store.pending


if __name__ == '__main__':
    main()
