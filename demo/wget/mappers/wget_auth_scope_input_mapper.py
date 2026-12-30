import os
import select
import shutil
import socket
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
        "has_auth": bool(auth),
    }


class WgetHttpAuthScope(InputMapper):
    """Tests GNU Wget HTTP credential scoping across path, port (same host), and host."""

    def setup(self):
        self.tmpdir = tempfile.mkdtemp(prefix=f"wget_scope_w{self.worker}_")
        self.out_path = os.path.join(self.tmpdir, "out")

        def _bind(ip):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((ip, 0))
            s.listen(8)
            return s, s.getsockname()[1]

        self.sock_a1, self.port_a1 = _bind("127.0.0.1")
        self.sock_a2, self.port_a2 = _bind("127.0.0.1")
        self.sock_b, self.port_b = _bind("127.0.0.2")
        self.sockets = [
            ("A1", self.sock_a1),
            ("A2_PORT", self.sock_a2),
            ("B_HOST", self.sock_b),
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
        for _, s in self.sockets:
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
        for _, s in self.sockets:
            try:
                s.close()
            except OSError:
                pass
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _wait_next_event(self, timeout=3.0):
        deadline = time.monotonic() + timeout
        listen_socks = [s for _, s in self.sockets]
        sock_to_label = {s: lbl for lbl, s in self.sockets}
        while time.monotonic() < deadline:
            watch = list(listen_socks)
            if self.conn is not None:
                watch.append(self.conn)
            r, _, _ = select.select(watch, [], [], 0.01)

            for s in listen_socks:
                if s in r:
                    new_conn, _ = s.accept()
                    req = _read_http_request(new_conn, timeout=2.0)
                    if req is not None:
                        if self.conn is not None:
                            try:
                                self.conn.close()
                            except OSError:
                                pass
                        self.conn = new_conn
                        self.conn_label = sock_to_label[s]
                        req["endpoint"] = self.conn_label
                        return {"event": "request", "request": req}
                    new_conn.close()

            if self.conn is not None and self.conn in r:
                req = _read_http_request(self.conn, timeout=2.0)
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
        auth_no_challenge = self.config.get("auth_no_challenge", False)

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
            "--http-user=alice",
            "--http-password=secret",
        ]
        if auth_no_challenge:
            cmd.append("--auth-no-challenge")
        cmd.append(f"http://127.0.0.1:{self.port_a1}/private/start")

        self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ev = self._wait_next_event(timeout=3.0)
        if ev.get("event") != "request":
            raise RuntimeError(f"wget did not send initial request: {ev}")

    def _respond(self, raw_response):
        if self.done:
            return {"event": "done"}
        if self.conn is None:
            return {"event": "no_conn"}
        try:
            self.conn.sendall(raw_response.encode("latin-1"))
        except OSError as exc:
            return {"event": "send_error", "error": str(exc)}
        return self._wait_next_event(timeout=3.0)

    @action(doc="200 OK")
    def ok(self):
        return self._respond(
            "HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
        )

    @action(doc="401 Basic challenge")
    def auth_basic(self):
        return self._respond(
            'HTTP/1.1 401 Unauthorized\r\nWWW-Authenticate: Basic realm="priv"\r\n'
            "Content-Length: 0\r\nConnection: keep-alive\r\n\r\n"
        )

    @action(doc="302 redirect within /private/ on same origin A1")
    def redir_a1_priv(self):
        loc = f"http://127.0.0.1:{self.port_a1}/private/sub"
        return self._respond(
            f"HTTP/1.1 302 Found\r\nLocation: {loc}\r\nContent-Length: 0\r\nConnection: keep-alive\r\n\r\n"
        )

    @action(doc="302 redirect to /public/page outside /private/ on same origin A1")
    def redir_a1_pub(self):
        loc = f"http://127.0.0.1:{self.port_a1}/public/page"
        return self._respond(
            f"HTTP/1.1 302 Found\r\nLocation: {loc}\r\nContent-Length: 0\r\nConnection: keep-alive\r\n\r\n"
        )

    @action(doc="302 redirect to same host 127.0.0.1 on DIFFERENT port A2_PORT")
    def redir_a2_port(self):
        loc = f"http://127.0.0.1:{self.port_a2}/other"
        return self._respond(
            f"HTTP/1.1 302 Found\r\nLocation: {loc}\r\nContent-Length: 0\r\nConnection: keep-alive\r\n\r\n"
        )

    @action(doc="302 redirect to DIFFERENT host 127.0.0.2 B_HOST")
    def redir_b_host(self):
        loc = f"http://127.0.0.2:{self.port_b}/other"
        return self._respond(
            f"HTTP/1.1 302 Found\r\nLocation: {loc}\r\nContent-Length: 0\r\nConnection: keep-alive\r\n\r\n"
        )
