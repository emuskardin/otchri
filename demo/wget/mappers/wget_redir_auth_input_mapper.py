import os
import select
import shutil
import socket
import subprocess
import tempfile
import time

from otchri.input_mapper import InputMapper, action


def _read_http_request(conn, timeout=2.0):
    """Read a single HTTP/1.1 request (headers + optional Content-Length body) from a socket."""
    conn.settimeout(timeout)
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = conn.recv(4096)
        if not chunk:
            return None
        buf += chunk
    header_part, rest = buf.split(b"\r\n\r\n", 1)
    lines = header_part.decode("latin-1").split("\r\n")
    req_line = lines[0]
    parts = req_line.split(" ")
    method = parts[0] if len(parts) > 0 else ""
    path = parts[1] if len(parts) > 1 else ""
    version = parts[2] if len(parts) > 2 else ""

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
        "version": version,
        "headers": headers,
        "auth_scheme": auth_scheme,
        "has_auth": bool(auth),
        "body": body.decode("latin-1"),
        "body_len": len(body),
    }


class WgetHttpRedirAuth(InputMapper):
    """Drives GNU Wget as an HTTP client against two local origins (Host A and Host B)."""

    def setup(self):
        self.tmpdir = tempfile.mkdtemp(prefix=f"wget_redir_w{self.worker}_")
        self.out_path = os.path.join(self.tmpdir, "out")

        self.sock_a = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock_a.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock_a.bind(("127.0.0.1", 0))
        self.sock_a.listen(8)
        self.port_a = self.sock_a.getsockname()[1]

        self.sock_b = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock_b.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock_b.bind(("127.0.0.2", 0))
        self.sock_b.listen(8)
        self.port_b = self.sock_b.getsockname()[1]

        self.proc = None
        self.conn = None
        self.conn_host = None
        self.done = False
        self.exit_code = None

    def _cleanup_query(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except OSError:
                pass
            self.conn = None
        self.conn_host = None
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
        # Drain any pending connections from the previous query.
        for s in (self.sock_a, self.sock_b):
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
        for s in (self.sock_a, self.sock_b):
            try:
                s.close()
            except OSError:
                pass
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _wait_next_event(self, timeout=3.0):
        """Wait for either the next HTTP request from wget (on existing or new conn) or wget exit."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            watch = [self.sock_a, self.sock_b]
            if self.conn is not None:
                watch.append(self.conn)
            r, _, _ = select.select(watch, [], [], 0.01)

            if self.sock_a in r:
                new_conn, _ = self.sock_a.accept()
                req = _read_http_request(new_conn, timeout=2.0)
                if req is not None:
                    if self.conn is not None:
                        try:
                            self.conn.close()
                        except OSError:
                            pass
                    self.conn = new_conn
                    self.conn_host = "A"
                    req["host"] = "A"
                    req["reused_conn"] = False
                    return {"event": "request", "request": req}
                new_conn.close()

            if self.sock_b in r:
                new_conn, _ = self.sock_b.accept()
                req = _read_http_request(new_conn, timeout=2.0)
                if req is not None:
                    if self.conn is not None:
                        try:
                            self.conn.close()
                        except OSError:
                            pass
                    self.conn = new_conn
                    self.conn_host = "B"
                    req["host"] = "B"
                    req["reused_conn"] = False
                    return {"event": "request", "request": req}
                new_conn.close()

            if self.conn is not None and self.conn in r:
                req = _read_http_request(self.conn, timeout=2.0)
                if req is not None:
                    req["host"] = self.conn_host
                    req["reused_conn"] = True
                    return {"event": "request", "request": req}
                # EOF on keep-alive connection: close it and continue waiting for new conn or exit.
                try:
                    self.conn.close()
                except OSError:
                    pass
                self.conn = None
                self.conn_host = None

            if self.proc.poll() is not None:
                # One last non-blocking check for any queued connection before reporting exit.
                r2, _, _ = select.select([self.sock_a, self.sock_b], [], [], 0)
                if r2:
                    continue
                rc = self.proc.returncode
                stderr = ""
                if self.proc.stderr is not None:
                    try:
                        stderr = self.proc.stderr.read().decode("latin-1", errors="replace")
                    except OSError:
                        stderr = ""
                saved = None
                if os.path.exists(self.out_path):
                    with open(self.out_path, "rb") as f:
                        saved = f.read().decode("latin-1", errors="replace")
                self.done = True
                self.exit_code = rc
                return {
                    "event": "exit",
                    "exit_code": rc,
                    "saved_len": len(saved) if saved is not None else None,
                    "saved": saved,
                    "stderr": stderr[:400],
                }

        return {"event": "timeout"}

    def reset(self):
        self._cleanup_query()
        self.done = False
        self.exit_code = None

        max_redirect = self.config.get("max_redirect", 3)
        initial_method = self.config.get("initial_method", "POST")
        auth_no_challenge = self.config.get("auth_no_challenge", False)

        cmd = [
            "wget",
            "--no-config",
            "--no-hsts",
            "--no-proxy",
            "--no-netrc",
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
        if initial_method == "POST":
            cmd.append("--post-data=k=v")
        elif initial_method != "GET":
            cmd.extend([f"--method={initial_method}", "--body-data=k=v"])
        cmd.append(f"http://127.0.0.1:{self.port_a}/start")

        self.proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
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

    @action(doc="Respond with 200 OK and body 'ok'")
    def ok(self):
        resp = (
            "HTTP/1.1 200 OK\r\n"
            "Content-Type: text/plain\r\n"
            "Content-Length: 2\r\n"
            "Connection: close\r\n"
            "\r\n"
            "ok"
        )
        return self._respond(resp)

    @action(
        doc="Respond with an HTTP redirect to host A or host B",
        params={
            "code": {
                "c301": 301,
                "c302": 302,
                "c303": 303,
                "c307": 307,
                "c308": 308,
            },
            "target": {
                "host_a": "host_a",
                "host_b": "host_b",
            },
        },
    )
    def redirect(self, code, target):
        reasons = {
            301: "Moved Permanently",
            302: "Found",
            303: "See Other",
            307: "Temporary Redirect",
            308: "Permanent Redirect",
        }
        if target == "host_a":
            loc = f"http://127.0.0.1:{self.port_a}/next"
        else:
            loc = f"http://127.0.0.2:{self.port_b}/next"
        resp = (
            f"HTTP/1.1 {code} {reasons.get(code, 'Redirect')}\r\n"
            f"Location: {loc}\r\n"
            "Content-Length: 0\r\n"
            "Connection: keep-alive\r\n"
            "\r\n"
        )
        return self._respond(resp)

    @action(
        doc="Respond with 401 Unauthorized (Basic or Digest challenge)",
        params={
            "scheme": {
                "basic": "basic",
                "digest": "digest",
            }
        },
    )
    def auth(self, scheme):
        if scheme == "basic":
            hdr = 'Basic realm="test"'
        else:
            hdr = 'Digest realm="test", nonce="deadbeef", qop="auth", algorithm=MD5'
        resp = (
            "HTTP/1.1 401 Unauthorized\r\n"
            f"WWW-Authenticate: {hdr}\r\n"
            "Content-Length: 0\r\n"
            "Connection: keep-alive\r\n"
            "\r\n"
        )
        return self._respond(resp)

    @action(
        doc="Respond with an HTTP error status",
        params={
            "code": {
                "c404": 404,
                "c500": 500,
                "c503": 503,
            }
        },
    )
    def error(self, code):
        reasons = {
            404: "Not Found",
            500: "Internal Server Error",
            503: "Service Unavailable",
        }
        resp = (
            f"HTTP/1.1 {code} {reasons.get(code, 'Error')}\r\n"
            "Content-Length: 0\r\n"
            "Connection: close\r\n"
            "\r\n"
        )
        return self._respond(resp)
