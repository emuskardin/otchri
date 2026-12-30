import os
import select
import shutil
import socket
import ssl
import subprocess
import tempfile
import time

from otchri.input_mapper import InputMapper, action


def _read_http_request(conn, timeout=2.0):
    conn.settimeout(timeout)
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = conn.recv(4096)
        if not chunk:
            return None
        buf += chunk
    header_part, rest = buf.split(b"\r\n\r\n", 1)
    lines = header_part.decode("latin-1").split("\r\n")
    parts = lines[0].split(" ")
    method = parts[0] if len(parts) > 0 else ""
    path = parts[1] if len(parts) > 1 else ""
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    content_length = int(headers.get("content-length", "0"))
    body = rest
    while len(body) < content_length:
        chunk = conn.recv(4096)
        if not chunk:
            break
        body += chunk
    auth = headers.get("authorization", "")
    auth_scheme = auth.split(" ", 1)[0] if auth else None
    return {
        "method": method,
        "path": path,
        "headers": headers,
        "auth_scheme": auth_scheme,
        "has_referer": "referer" in headers,
        "cookie": headers.get("cookie"),
    }


class WgetHttpsDowngrade(InputMapper):
    """Tests GNU Wget HTTPS <-> HTTP scheme transitions for Basic auth, Referer, and Secure cookies."""

    def setup(self):
        self.tmpdir = tempfile.mkdtemp(prefix=f"wget_https_w{self.worker}_")
        self.out_path = os.path.join(self.tmpdir, "out")
        self.cert_file = self.config["cert_file"]
        self.key_file = self.config["key_file"]
        self.ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ssl_ctx.load_cert_chain(self.cert_file, self.key_file)

        def _bind(ip):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((ip, 0))
            s.listen(8)
            return s, s.getsockname()[1]

        self.sock_https_a, self.port_https_a = _bind("127.0.0.1")
        self.sock_http_a, self.port_http_a = _bind("127.0.0.1")
        self.sock_https_b, self.port_https_b = _bind("127.0.0.2")
        self.sockets = [
            ("HTTPS_A", self.sock_https_a, True),
            ("HTTP_A", self.sock_http_a, False),
            ("HTTPS_B", self.sock_https_b, True),
        ]

        self.proc = None
        self.conn = None
        self.conn_label = None
        self.done = False

    def _cleanup_query(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except OSError:
                pass
            self.conn = None
        self.conn_label = None
        if self.proc is not None:
            if self.proc.poll() is None:
                try:
                    self.proc.kill()
                except OSError:
                    pass
            try:
                self.proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
            self.proc = None
        for _, s, _ in self.sockets:
            while True:
                r, _, _ = select.select([s], [], [], 0)
                if not r:
                    break
                try:
                    c, _ = s.accept()
                    c.close()
                except OSError:
                    break
        if os.path.exists(self.out_path):
            try:
                os.remove(self.out_path)
            except OSError:
                pass

    def teardown(self):
        self._cleanup_query()
        for _, s, _ in self.sockets:
            try:
                s.close()
            except OSError:
                pass
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _wait_next_event(self, timeout=3.0):
        deadline = time.monotonic() + timeout
        listen_socks = [s for _, s, _ in self.sockets]
        sock_meta = {s: (lbl, is_tls) for lbl, s, is_tls in self.sockets}
        while time.monotonic() < deadline:
            watch = list(listen_socks)
            if self.conn is not None:
                watch.append(self.conn)
            r, _, _ = select.select(watch, [], [], 0.01)

            for s in listen_socks:
                if s in r:
                    raw_conn, _ = s.accept()
                    lbl, is_tls = sock_meta[s]
                    try:
                        if is_tls:
                            raw_conn.settimeout(2.0)
                            new_conn = self.ssl_ctx.wrap_socket(raw_conn, server_side=True)
                        else:
                            new_conn = raw_conn
                        req = _read_http_request(new_conn, timeout=2.0)
                    except (OSError, ssl.SSLError):
                        try:
                            raw_conn.close()
                        except OSError:
                            pass
                        continue
                    if req is not None:
                        if self.conn is not None:
                            try:
                                self.conn.close()
                            except OSError:
                                pass
                        self.conn = new_conn
                        self.conn_label = lbl
                        req["endpoint"] = lbl
                        return {"event": "request", "request": req}
                    try:
                        new_conn.close()
                    except OSError:
                        pass

            if self.conn is not None and self.conn in r:
                try:
                    req = _read_http_request(self.conn, timeout=2.0)
                except (OSError, ssl.SSLError):
                    req = None
                if req is not None:
                    req["endpoint"] = self.conn_label
                    return {"event": "request", "request": req}
                try:
                    self.conn.close()
                except OSError:
                    pass
                self.conn = None
                self.conn_label = None

            if self.proc.poll() is not None:
                r2, _, _ = select.select(listen_socks, [], [], 0)
                if r2:
                    continue
                rc = self.proc.returncode
                self.done = True
                return {"event": "exit", "exit_code": rc}

        return {"event": "timeout"}

    def reset(self):
        self._cleanup_query()
        self.done = False
        max_redirect = self.config.get("max_redirect", 2)
        cmd = [
            "wget",
            "--no-config",
            "--no-hsts",
            "--no-proxy",
            "--no-netrc",
            "-q",
            "-O",
            self.out_path,
            "--tries=1",
            f"--max-redirect={max_redirect}",
            "--timeout=2",
            f"--ca-certificate={self.cert_file}",
            "--http-user=alice",
            "--http-password=secret",
            "--referer=https://secret.example/ref",
            f"https://127.0.0.1:{self.port_https_a}/start",
        ]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ev = self._wait_next_event(timeout=3.0)
        if ev.get("event") != "request":
            raise RuntimeError(f"wget did not send initial HTTPS request: {ev}")

    def _respond(self, raw_response):
        if self.done:
            return {"event": "done"}
        if self.conn is None:
            return {"event": "no_conn"}
        try:
            self.conn.sendall(raw_response.encode("latin-1"))
        except (OSError, ssl.SSLError) as exc:
            return {"event": "send_error", "error": str(exc)}
        return self._wait_next_event(timeout=3.0)

    @action(doc="200 OK")
    def ok(self):
        return self._respond("HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")

    @action(doc="401 Basic challenge")
    def auth_basic(self):
        return self._respond(
            'HTTP/1.1 401 Unauthorized\r\nWWW-Authenticate: Basic realm="tls"\r\n'
            "Content-Length: 0\r\nConnection: close\r\n\r\n"
        )

    @action(doc="302 redirect to same HTTPS origin HTTPS_A with Secure cookie")
    def set_sec_redir_https_a(self):
        loc = f"https://127.0.0.1:{self.port_https_a}/next"
        return self._respond(
            f"HTTP/1.1 302 Found\r\nSet-Cookie: sec=1; Path=/; Secure\r\nLocation: {loc}\r\n"
            "Content-Length: 0\r\nConnection: close\r\n\r\n"
        )

    @action(doc="302 downgrade redirect to plain HTTP on same host HTTP_A")
    def redir_http_a(self):
        loc = f"http://127.0.0.1:{self.port_http_a}/next"
        return self._respond(
            f"HTTP/1.1 302 Found\r\nLocation: {loc}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        )

    @action(doc="302 redirect to same HTTPS origin HTTPS_A")
    def redir_https_a(self):
        loc = f"https://127.0.0.1:{self.port_https_a}/next"
        return self._respond(
            f"HTTP/1.1 302 Found\r\nLocation: {loc}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        )

    @action(doc="302 redirect to different HTTPS host HTTPS_B")
    def redir_https_b(self):
        loc = f"https://127.0.0.2:{self.port_https_b}/next"
        return self._respond(
            f"HTTP/1.1 302 Found\r\nLocation: {loc}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        )
