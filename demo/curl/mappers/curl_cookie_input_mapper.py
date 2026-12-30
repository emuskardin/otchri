import http.server
import os
import shutil
import ssl
import subprocess
import tempfile
import threading

from otchri.input_mapper import InputMapper, action


SET_COOKIE_HTTP = {
    "plain": "c=http_plain; Path=/p",
    "secure_attr": "c=http_sec; Path=/p; Secure",
    "domain": "c=http_dom; Domain=a.example; Path=/",
    "delete_maxage0": "c=gone; Path=/p; Max-Age=0",
    "delete_dom": "c=gone; Domain=a.example; Path=/; Max-Age=0",
    "host_prefix_nosec": "__Host-h=from_http; Path=/",
    "host_prefix_lower": "__host-h=lower_http; Path=/",
}

SET_COOKIE_HTTPS = {
    "secure_host": "c=https_sec; Path=/p; Secure",
    "secure_dom": "c=https_sec_dom; Domain=a.example; Path=/; Secure",
    "persistent_sec": "c=https_pers; Path=/p; Max-Age=3600; Secure",
    "host_ok": "__Host-h=ok; Path=/; Secure",
    "host_lower": "__host-h=lower_ok; Path=/p",
    "delete_host": "c=gone; Path=/p; Max-Age=0",
}


class _CookieServer(http.server.HTTPServer):
    allow_reuse_address = True

    def __init__(self, server_address, handler_cls, scheme):
        super().__init__(server_address, handler_cls)
        self.scheme = scheme
        self.next_set_cookie = None
        self.last_request = None


class _CookieHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        self.server.last_request = {
            "scheme": self.server.scheme,
            "host": self.headers.get("Host", "").split(":", 1)[0],
            "path": self.path,
            "cookie": self.headers.get("Cookie"),
        }
        sc = self.server.next_set_cookie
        self.server.next_set_cookie = None

        self.send_response(200)
        if sc is not None:
            self.send_header("Set-Cookie", sc)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")


class CurlCookieInputMapper(InputMapper):
    """Drives curl -b/-c against local HTTP and HTTPS servers to learn cookie state."""

    def setup(self):
        self.tmpdir = tempfile.mkdtemp(prefix=f"otchri_cookie_w{self.worker}_")
        self.jar_path = os.path.join(self.tmpdir, "cookies.txt")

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

        self.http_srv = _CookieServer(("127.0.0.1", 0), _CookieHandler, "http")
        self.port_http = self.http_srv.server_address[1]

        self.https_srv = _CookieServer(("127.0.0.1", 0), _CookieHandler, "https")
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
        if os.path.exists(self.jar_path):
            os.remove(self.jar_path)
        self.http_srv.next_set_cookie = None
        self.https_srv.next_set_cookie = None

    def _run_curl(self, scheme, host, path, set_cookie=None, extra_args=None):
        srv = self.https_srv if scheme == "https" else self.http_srv
        port = self.port_https if scheme == "https" else self.port_http
        srv.next_set_cookie = set_cookie
        srv.last_request = None

        cmd = [
            "curl",
            "-sS",
            "-k",
            "--http1.1",
            "--no-alpn",
            "-b",
            self.jar_path,
            "-c",
            self.jar_path,
            "--resolve",
            f"a.example:{port}:127.0.0.1",
            "--resolve",
            f"sub.a.example:{port}:127.0.0.1",
            "--resolve",
            f"b.example:{port}:127.0.0.1",
        ]
        if extra_args:
            cmd.extend(extra_args)
        cmd.append(f"{scheme}://{host}:{port}{path}")

        res = subprocess.run(cmd, capture_output=True, text=True, timeout=5.0)
        jar_entries = []
        if os.path.exists(self.jar_path):
            with open(self.jar_path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.rstrip("\n")
                    if line and not line.startswith("# ") and line != "#":
                        # Keep Netscape cookie jar lines (including #HttpOnly_)
                        jar_entries.append(line)

        return {
            "exit_code": res.returncode,
            "stderr": res.stderr.strip(),
            "sent": srv.last_request,
            "jar_count": len(jar_entries),
            "jar_lines": jar_entries,
        }

    @action(
        doc="Send Set-Cookie over HTTP (http://a.example/p/set)",
        params={"header": SET_COOKIE_HTTP},
    )
    def set_http(self, header):
        return self._run_curl("http", "a.example", "/p/set", set_cookie=header)

    @action(
        doc="Send Set-Cookie over HTTPS (https://a.example/p/set)",
        params={"header": SET_COOKIE_HTTPS},
    )
    def set_https(self, header):
        return self._run_curl("https", "a.example", "/p/set", set_cookie=header)

    @action(doc="GET http://a.example/p/check and observe sent Cookie header")
    def get_http_p(self):
        return self._run_curl("http", "a.example", "/p/check")

    @action(doc="GET https://a.example/p/check and observe sent Cookie header")
    def get_https_p(self):
        return self._run_curl("https", "a.example", "/p/check")

    @action(doc="GET http://a.example/prefix (tests RFC 6265 Path=/p boundary)")
    def get_http_prefix(self):
        return self._run_curl("http", "a.example", "/prefix")

    @action(doc="GET https://sub.a.example/p/check (tests subdomain & __Host- isolation)")
    def get_https_sub(self):
        return self._run_curl("https", "sub.a.example", "/p/check")

    @action(doc="GET https://a.example/ (tests root path)")
    def get_https_root(self):
        return self._run_curl("https", "a.example", "/")

    @action(doc="GET https://a.example/p/check with -j (junk session cookies)")
    def get_https_junk(self):
        return self._run_curl("https", "a.example", "/p/check", extra_args=["-j"])
