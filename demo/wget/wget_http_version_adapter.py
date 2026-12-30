import os
import select
import shutil
import socket
import subprocess
import tempfile
import time

from otchri.adapter import Adapter, action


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
    return {
        "method": method,
        "path": path,
        "version": version,
        "body_len": len(body),
    }


class WgetHttpVersion(Adapter):
    """Tests GNU Wget against HTTP/1.0 vs HTTP/1.1 responses (framing, redirects, persistence)."""

    def setup(self):
        self.tmpdir = tempfile.mkdtemp(prefix=f"wget_hver_w{self.worker}_")
        self.out_path = os.path.join(self.tmpdir, "out")
        self.http_ver = self.config.get("http_version", "1.0")
        self.max_redirect = self.config.get("max_redirect", 2)

        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]

        self.proc = None
        self.conn = None
        self.done = False

    def _cleanup_query(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except OSError:
                pass
            self.conn = None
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
        while True:
            r, _, _ = select.select([self.sock], [], [], 0)
            if not r:
                break
            try:
                c, _ = self.sock.accept()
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
        try:
            self.sock.close()
        except OSError:
            pass
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _wait_next_event(self, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            watch = [self.sock]
            if self.conn is not None:
                watch.append(self.conn)
            r, _, _ = select.select(watch, [], [], 0.01)

            if self.sock in r:
                new_conn, _ = self.sock.accept()
                req = _read_http_request(new_conn, timeout=2.0)
                if req is not None:
                    if self.conn is not None:
                        try:
                            self.conn.close()
                        except OSError:
                            pass
                    self.conn = new_conn
                    req["reused_conn"] = False
                    return {"event": "request", "request": req}
                new_conn.close()

            if self.conn is not None and self.conn in r:
                req = _read_http_request(self.conn, timeout=2.0)
                if req is not None:
                    req["reused_conn"] = True
                    return {"event": "request", "request": req}
                try:
                    self.conn.close()
                except OSError:
                    pass
                self.conn = None

            if self.proc.poll() is not None:
                r2, _, _ = select.select([self.sock], [], [], 0)
                if r2:
                    continue
                rc = self.proc.returncode
                saved = None
                if os.path.exists(self.out_path):
                    with open(self.out_path, "rb") as f:
                        saved = f.read().decode("latin-1", errors="replace")
                self.done = True
                return {"event": "exit", "exit_code": rc, "saved": saved}

        return {"event": "timeout"}

    def reset(self):
        self._cleanup_query()
        self.done = False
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
            f"--max-redirect={self.max_redirect}",
            "--timeout=2",
            "--post-data=k=v",
            f"http://127.0.0.1:{self.port}/start",
        ]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ev = self._wait_next_event(timeout=3.0)
        if ev.get("event") != "request":
            raise RuntimeError(f"wget did not send initial request: {ev}")

    def _respond(self, raw_response, close_after=False):
        if self.done:
            return {"event": "done"}
        if self.conn is None:
            return {"event": "no_conn"}
        try:
            self.conn.sendall(raw_response.encode("latin-1"))
            if close_after:
                self.conn.close()
                self.conn = None
        except OSError as exc:
            return {"event": "send_error", "error": str(exc)}
        return self._wait_next_event(timeout=3.0)

    @action(doc="200 OK with Content-Length: 5 and body 'hello'")
    def ok_cl(self):
        return self._respond(
            f"HTTP/{self.http_ver} 200 OK\r\nContent-Length: 5\r\n\r\nhello",
            close_after=True,
        )

    @action(doc="200 OK without Content-Length (EOF-delimited body 'hello')")
    def ok_eof(self):
        return self._respond(
            f"HTTP/{self.http_ver} 200 OK\r\n\r\nhello",
            close_after=True,
        )

    @action(doc="200 OK with Transfer-Encoding: chunked (HTTP/1.1-only per RFC 9112 §6.1)")
    def ok_chunked(self):
        return self._respond(
            f"HTTP/{self.http_ver} 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n",
            close_after=True,
        )

    @action(doc="200 OK with conflicting duplicate Content-Length: 3 and Content-Length: 5 (RFC 9112 §6.3 must reject)")
    def ok_dup_cl(self):
        return self._respond(
            f"HTTP/{self.http_ver} 200 OK\r\nContent-Length: 3\r\nContent-Length: 5\r\n\r\nhello",
            close_after=True,
        )

    @action(doc="100 Continue followed by 200 OK")
    def ok_100_then_200(self):
        return self._respond(
            f"HTTP/{self.http_ver} 100 Continue\r\n\r\nHTTP/{self.http_ver} 200 OK\r\nContent-Length: 5\r\n\r\nhello",
            close_after=True,
        )

    @action(doc="302 Found to /next without Connection header (tests persistence default and POST->GET)")
    def redir_302(self):
        loc = f"http://127.0.0.1:{self.port}/next"
        return self._respond(
            f"HTTP/{self.http_ver} 302 Found\r\nLocation: {loc}\r\nContent-Length: 0\r\n\r\n",
            close_after=False,
        )

    @action(doc="307 Temporary Redirect to /next without Connection header (tests persistence default and POST preservation)")
    def redir_307(self):
        loc = f"http://127.0.0.1:{self.port}/next"
        return self._respond(
            f"HTTP/{self.http_ver} 307 Temporary Redirect\r\nLocation: {loc}\r\nContent-Length: 0\r\n\r\n",
            close_after=False,
        )
