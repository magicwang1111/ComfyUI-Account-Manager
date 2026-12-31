"""普通账号直连示例，详见 docs/ComfyUI-API请求规范-220.md。"""
import argparse
from getpass import getpass
import mimetypes
import os
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

import requests


class RequestRejected(RuntimeError):
    def __init__(self, message, status, code, retry_after):
        super().__init__(message)
        self.status = status
        self.code = code
        self.retry_after = retry_after


def check(response):
    if 200 <= response.status_code < 300:
        return
    try:
        data = response.json()
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    code = data.get('error')
    if isinstance(code, dict):
        code = code.get('type')
    delay = max((int(str(v)) for v in (response.headers.get('Retry-After'), data.get('retry_after'))
                 if re.fullmatch(r'[0-9]{1,9}', str(v))), default=0)
    hint = f'，至少等待 {delay} 秒' if delay and data.get('retryable') is True else ''
    raise RequestRejected(f"HTTP {response.status_code} {code or '请求失败'}，"
                       f"request_id={data.get('request_id', '-')}{hint}",
                       response.status_code, code, delay if data.get('retryable') is True else 0)


class Client:
    def __init__(self):
        self.base = os.environ['COMFY_BASE'].rstrip('/')
        url = urlsplit(self.base)
        if url.scheme != 'https' or not url.hostname or url.username is not None or url.query or url.fragment:
            raise ValueError('COMFY_BASE 请填写不含账号、参数和片段的 HTTPS 入口')
        self.next_call = {}
        self.cert = (os.environ['COMFY_CLIENT_CERT'], os.environ['COMFY_CLIENT_KEY'])
        key = os.getenv('COMFY_API_KEY') or getpass('Account Manager API Key：')
        if not re.fullmatch(r'am_live_[a-f0-9]{24}\.[A-Za-z0-9_-]{43}', key):
            raise ValueError('请使用安全中心签发的独立 API Key')
        self.headers = {'Authorization': 'Bearer ' + key}

    def submit(self, filename):
        import json
        graph = json.loads(Path(filename).read_text(encoding='utf-8-sig'))
        if not isinstance(graph, dict) or not graph:
            raise ValueError('请提供 API 格式的节点表')
        body = graph if set(graph) == {'prompt'} else {'prompt': graph}
        return self.call('POST', '/am/api/prompt', json=body)['prompt_id']

    def call(self, method, path, group=None, **kwargs):
        if group:
            time.sleep(max(0, self.next_call.get(group, 0) - time.monotonic()))
        with requests.request(method, self.base + path, headers=self.headers, cert=self.cert,
                              allow_redirects=False, timeout=(10, 130), **kwargs) as response:
            if group:
                self.next_call[group] = time.monotonic() + {'poll': 6, 'list': 16, 'upload': 61}[group]
            check(response)
            return response.json()

    def upload(self, filename):
        path = Path(filename)
        mime = mimetypes.guess_type(path.name)[0] or ''
        kind = mime.partition('/')[0]
        if kind not in ('image', 'video') or not path.is_file():
            raise ValueError('请选择图片或视频文件，并检查扩展名')
        limits = self.call('GET', '/am/uploads/limits', 'poll')
        if not 0 < path.stat().st_size <= limits[kind]:
            raise ValueError(f'文件为空或超过 {limits[kind]} 字节，请检查或压缩')
        with path.open('rb') as stream:
            return self.call('POST', '/upload/image', 'upload', data={'type': 'input'},
                             files={'image': (path.name, stream, mime)})

    def jobs(self, offset=0):
        return self.call('GET', '/api/jobs', 'list', params={'limit': 20, 'offset': offset})

    def status(self, job_id):
        return self.call('GET', '/api/jobs/' + job_id, 'poll')['status']

    def wait(self, job_id):
        for _ in range(100):
            state = self.status(job_id)
            print(state, flush=True)
            if state not in ('pending', 'in_progress'):
                return state
        raise RuntimeError('已查询 100 次，停止等待。任务仍可能在运行')

    def outputs(self, job_id):
        history = self.call('GET', '/history/' + job_id, 'poll')
        files = []
        for node in history.get(job_id, {}).get('outputs', {}).values():
            for values in node.values():
                if isinstance(values, list):
                    files.extend(v for v in values if isinstance(v, dict)
                                 and v.get('type') == 'output' and v.get('filename'))
        return files

    def download(self, item, destination):
        params = {'filename': item['filename'], 'subfolder': item.get('subfolder', ''), 'type': 'output'}
        with requests.get(self.base + '/view', headers=self.headers, cert=self.cert, params=params, stream=True,
                          timeout=(10, 130), allow_redirects=False) as response:
            check(response)
            if response.status_code != 200 or 'text/html' in response.headers.get('Content-Type', ''):
                raise RuntimeError('未收到完整文件，请核对入口和授权状态')
            path = Path(destination)
            with path.open('xb') as output:
                try:
                    for chunk in response.iter_content(256 * 1024):
                        output.write(chunk)
                    output.flush()
                except BaseException:
                    output.close()
                    path.unlink(missing_ok=True)
                    raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    commands.add_parser('submit').add_argument('workflow')
    commands.add_parser('upload').add_argument('file')
    commands.add_parser('jobs').add_argument('--offset', type=int, default=0)
    for name in ('status', 'wait', 'outputs', 'download', 'cancel'):
        command = commands.add_parser(name)
        command.add_argument('id')
        if name == 'download':
            command.add_argument('index', type=int)
            command.add_argument('destination')
        if name == 'cancel':
            command.add_argument('--confirm', action='store_true', required=True)
    args = parser.parse_args()
    if hasattr(args, 'id') and not re.fullmatch(r'[a-zA-Z0-9_-]+', args.id):
        parser.error('请填写任务 ID')
    if args.action == 'cancel':
        parser.error('独立密钥不含取消权限，请在网页中取消本人任务')
    api = Client()
    if args.action == 'jobs':
        page = api.jobs(args.offset)
        for job in page['jobs']:
            print(job['id'], job['status'])
        print(page['pagination'])
    elif args.action == 'upload':
        print(api.upload(args.file))
    elif args.action == 'download':
        files = api.outputs(args.id)
        if not 0 <= args.index < len(files):
            parser.error(f'共有 {len(files)} 个输出文件，请检查任务和序号')
        api.download(files[args.index], args.destination)
        print('已保存', args.destination)
    elif args.action == 'submit':
        print(api.submit(args.workflow))
    elif args.action == 'outputs':
        for index, item in enumerate(api.outputs(args.id)):
            print(index, item.get('subfolder', ''), item['filename'])
    elif args.action == 'wait':
        api.wait(args.id)
    else:
        print(api.status(args.id))


if __name__ == '__main__':
    try:
        main()
    except requests.RequestException:
        raise SystemExit('网络或响应异常，请核实操作结果后再决定是否重试')
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        raise SystemExit(str(exc))
