import http.server
import os
import shutil
import ssl
import subprocess
import tempfile
import threading

from otchri.input_mapper import InputMapper, action


STS_HEADERS = {
    "max_age": "max-age=3600",
    "include_sub": "max-age=3600; includeSubDomains",
    "zero": "max-age=0",
    "quoted": 'max-age="3600"',
    "dup_max_age": "max-age=3600; max-age=0",
    "dup_zero_first": "max-age=0; max-age=3600",
    "invalid_neg": "max-age=-1",
    "sub_only": "includeSubDomains",
}


class _HstsServer(http.server.HTTPServer):
    allow_reuse_address = True

    def __init__(self, server_address, handler_cls, scheme):
        super().__init__(server_address, handler_cls)
        self.scheme = scheme
        self.next_sts = None
        self.last_request = None


class _HstsHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        self.server.last_request = {
            "scheme": self.server.scheme,
            "host": self.headers.get("Host", ""),
            "path": self.path,
        }
        sts = self.server.next_sts
        self.server.next_sts = None

        self.send_response(200)
        if sts is not None:
            self.send_header("Strict-Transport-Security", sts)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")


class CurlHstsInputMapper(InputMapper):
    """Drives curl --hsts against local HTTP and HTTPS servers via --connect-to."""

    def setup(self):
        self.tmpdir = tempfile.mkdtemp(prefix=f"otchri_hsts_w{self.worker}_")
        self.hsts_path = os.path.join(self.tmpdir, "hsts.txt")

        cert_path = os.path.join(self.tmpdir, "cert.pem")
        key_path = os.path.join(self.tmpdir, "key.pem")
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:prime256v1",
                "-keyout",
                key_path,
                "-out",
                cert_path,
                "-days",
                "1",
                "-nodes",
                "-subj",
                "/CN=a.example",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        self.http_srv = _HstsServer(("127.0.0.1", 0), _HstsHandler, "http")
        self.port_http = self.http_srv.server_address[1]

        self.https_srv = _HstsServer(("127.0.0.1", 0), _HstsHandler, "https")
        self.port_https = self.https_srv.server_address[1]
        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)
        self.https_srv.socket = ssl_ctx.wrap_socket(self.https_srv.socket, server_side=True)

        self.http_thread = threading.Thread(target=self.http_srv.serve_forever, daemon=True)
        self.https_thread = threading.Thread(target=self.https_srv.serve_forever, daemon=True)
        self.http_thread.start()
        self.https_thread.start()

    def teardown(self):
        self.http_srv.shutdown()
        self.http_srv.server_close()
        self.https_srv.shutdown()
        self.https_srv.server_close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def reset(self):
        if os.path.exists(self.hsts_path):
            os.remove(self.hsts_path)
        self.http_srv.next_sts = None
        self.https_srv.next_sts = None

    def _run_curl(self, url, sts_http=None, sts_https=None):
        self.http_srv.next_sts = sts_http
        self.https_srv.next_sts = sts_https
        self.http_srv.last_request = None
        self.https_srv.last_request = None

        cmd = [
            "curl",
            "-sS",
            "-k",
            "--http1.1",
            "--no-alpn",
            "--hsts",
            self.hsts_path,
            "--connect-to",
            f"a.example:80:127.0.0.1:{self.port_http}",
            "--connect-to",
            f"a.example:443:127.0.0.1:{self.port_https}",
            "--connect-to",
            f"sub.a.example:80:127.0.0.1:{self.port_http}",
            "--connect-to",
            f"sub.a.example:443:127.0.0.1:{self.port_https}",
            "--connect-to",
            f"b.example:80:127.0.0.1:{self.port_http}",
            "--connect-to",
            f"b.example:443:127.0.0.1:{self.port_https}",
            "--connect-to",
            f"a.example:8080:127.0.0.1:{self.port_http}",
            url,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=5.0)
        hsts_entries = []
        if os.path.exists(self.hsts_path):
            with open(self.hsts_path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        hsts_entries.append(line)

        hit = self.https_srv.last_request or self.http_srv.last_request
        return {
            "exit_code": res.returncode,
            "stderr": res.stderr.strip(),
            "hit": hit,
            "hsts_count": len(hsts_entries),
            "hsts_lines": hsts_entries,
        }

    @action(
        doc="GET https://a.example/ with Strict-Transport-Security header",
        params={"header": STS_HEADERS},
    )
    def https_sts(self, header):
        return self._run_curl("https://a.example/", sts_https=header)

    @action(doc="GET http://a.example/ where HTTP server sends STS max-age=3600")
    def http_sts(self):
        return self._run_curl("http://a.example/", sts_http="max-age=3600")

    @action(doc="GET https://sub.a.example/ with STS max-age=0")
    def https_sub_zero(self):
        return self._run_curl("https://sub.a.example/", sts_https="max-age=0")

    @action(doc="GET http://a.example/ and check if upgraded to HTTPS")
    def fetch_http_root(self):
        return self._run_curl("http://a.example/")

    @action(doc="GET http://sub.a.example/ and check if upgraded to HTTPS")
    def fetch_http_sub(self):
        return self._run_curl("http://sub.a.example/")

    @action(doc="GET http://b.example/ and check if upgraded to HTTPS")
    def fetch_http_b(self):
        return self._run_curl("http://b.example/")

    @action(doc="GET http://a.example:8080/ (non-default port)")
    def fetch_http_8080(self):
        return self._run_curl("http://a.example:8080/")
