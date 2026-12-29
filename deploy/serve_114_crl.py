"""Serve a single public DER CRL for Windows clients."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


class Handler(BaseHTTPRequestHandler):
    timeout = 5
    server_version = 'CRL'
    sys_version = ''

    def do_HEAD(self):
        if self.path != '/114.crl':
            self.send_error(404)
            return
        data = Path('/var/lib/am114-crl/114.crl').read_bytes()
        self.send_response(200)
        self.send_header('Content-Type', 'application/pkix-crl')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'public, max-age=3600')
        self.end_headers()
        if self.command == 'GET':
            self.wfile.write(data)

    do_GET = do_HEAD

    def log_message(self, *args):
        pass


if __name__ == '__main__':
    ThreadingHTTPServer(('172.16.4.114', 80), Handler).serve_forever()
