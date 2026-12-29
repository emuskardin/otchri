import os
import ssl
import subprocess
from email.utils import formatdate, parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from shutil import rmtree
from tempfile import TemporaryDirectory
from threading import Thread

from otchri.adapter import Adapter, action

REVISIONS = ((1700000000, b'first version\n'), (1700003600, b'second and longer version\n'))


class Wget(Adapter):
    def setup(self):
        self.scratch = TemporaryDirectory(prefix='otchri-wget-')
        self.directory = Path(self.scratch.name) / 'downloads'
        self.file = self.directory / 'document.txt'
        target = self

        class Origin(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def do_GET(self):
                self.serve()

            def do_HEAD(self):
                self.serve()

            def serve(self):
                mtime, body = REVISIONS[target.revision]
                since = self.headers.get('If-Modified-Since')
                status = 200
                if self.path != '/document.txt':
                    status = 404
                elif since and parsedate_to_datetime(since).timestamp() >= mtime:
                    status = 304
                target.requests.append({'method': self.command, 'path': self.path,
                                        'if_modified_since': since, 'status': status})
                self.send_response(status)
                self.send_header('Last-Modified', formatdate(mtime, usegmt=True))
                if status == 200:
                    self.send_header('Content-Length', str(len(body)))
                elif status == 404:
                    self.send_header('Content-Length', '0')
                self.end_headers()
                if status == 200 and self.command == 'GET':
                    self.wfile.write(body)

            def log_message(self, *_):
                pass

        self.server = HTTPServer(('127.0.0.1', 0), Origin)
        scheme = 'http'
        self.tls_flags = []
        if self.config.get('https'):
            cert = Path(self.scratch.name) / 'origin.pem'
            key = Path(self.scratch.name) / 'origin.key'
            subprocess.run(
                ['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                 '-subj', '/CN=127.0.0.1', '-addext', 'subjectAltName=IP:127.0.0.1',
                 '-keyout', str(key), '-out', str(cert)],
                check=True, capture_output=True, timeout=5,
            )
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert, key)
            self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
            self.tls_flags = [f'--ca-certificate={cert}']
            scheme = 'https'
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f'{scheme}://127.0.0.1:{self.server.server_port}/document.txt'

    def teardown(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.scratch.cleanup()

    def reset(self):
        if self.directory.exists():
            rmtree(self.directory)
        self.directory.mkdir()
        self.revision = 0
        self.requests = []

    def snapshot(self):
        return {p.name: {'body': p.read_text(), 'mtime_ns': p.stat().st_mtime_ns}
                for p in sorted(self.directory.iterdir())}

    def observation(self, before, result=None):
        return {'before': before, 'after': self.snapshot(), 'requests': self.requests,
                'remote_body': REVISIONS[self.revision][1].decode(),
                'exit': None if result is None else result.returncode,
                'stderr': '' if result is None else result.stderr}

    def download(self, *flags):
        before = self.snapshot()
        self.requests = []
        result = subprocess.run(
            [self.config['wget'], '--no-config', '--no-proxy', '--tries=1', '--timeout=3',
             '--no-verbose', *self.tls_flags, *flags, self.url],
            cwd=self.directory, env={**os.environ, 'LC_ALL': 'C'},
            capture_output=True, text=True, timeout=5, check=False,
        )
        return self.observation(before, result)

    @action
    def timestamp(self):
        return self.download('--timestamping')

    @action
    def timestamp_head(self):
        return self.download('--timestamping', '--no-if-modified-since')

    @action
    def no_clobber(self):
        return self.download('--no-clobber')

    @action
    def publish_newer(self):
        before = self.snapshot()
        self.requests = []
        self.revision = 1
        return self.observation(before)

    @action
    def truncate_local(self):
        before = self.snapshot()
        self.requests = []
        if self.file.exists():
            stat = self.file.stat()
            self.file.write_bytes(b'')
            os.utime(self.file, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        return self.observation(before)

    @action
    def remove_local(self):
        before = self.snapshot()
        self.requests = []
        self.file.unlink(missing_ok=True)
        return self.observation(before)
