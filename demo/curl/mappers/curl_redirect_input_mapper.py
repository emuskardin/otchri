import os
import select
import shutil
import socket
import ssl
import subprocess
import tempfile
import time

from otchri.input_mapper import InputMapper, action


def _read_http_request(sock, timeout=2.0):
    """Read one HTTP/1.1 request from sock. Return None on clean EOF before headers."""
    sock.settimeout(timeout)
    buf = b""
    while b"\r\n\r\n" not in buf:
        try:
            chunk = sock.recv(4096)
        except ssl.SSLWantReadError:
            continue
        except (TimeoutError, ConnectionResetError, BrokenPipeError, ssl.SSLError):
            return None
        if not chunk:
            if not buf:
                return None
            break
        buf += chunk

    if b"\r\n\r\n" not in buf:
        return None

    head, body = buf.split(b"\r\n\r\n", 1)
    lines = head.decode("iso-8859-1").split("\r\n")
    request_line = lines[0]
    parts = request_line.split(" ", 2)
    method = parts[0] if len(parts) > 0 else ""
    target = parts[1] if len(parts) > 1 else ""
    version = parts[2] if len(parts) > 2 else ""

    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            k_low = k.strip().lower()
            v_str = v.strip()
            if k_low in headers:
                headers[k_low] = headers[k_low] + ", " + v_str
            else:
                headers[k_low] = v_str

    content_length = int(headers.get("content-length", "0") or "0")
    while len(body) < content_length:
        try:
            chunk = sock.recv(content_length - len(body))
        except ssl.SSLWantReadError:
            continue
        except (TimeoutError, ConnectionResetError, BrokenPipeError, ssl.SSLError):
            break
        if not chunk:
            break
        body += chunk

    return {
        "method": method,
        "target": target,
        "version": version,
        "headers": headers,
        "body": body.decode("iso-8859-1"),
    }


class CurlRedirectInputMapper(InputMapper):
    """Drives curl -L as an interactive HTTP client against local loopback origins."""

    def setup(self):
        self.tmpdir = tempfile.mkdtemp(prefix=f"otchri_curl_w{self.worker}_")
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
        self.ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ssl_ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)

        self.srv_tls1 = self._listen()
        self.srv_tls2 = self._listen()
        self.srv_http = self._listen()
        self.port_tls1 = self.srv_tls1.getsockname()[1]
        self.port_tls2 = self.srv_tls2.getsockname()[1]
        self.port_http = self.srv_http.getsockname()[1]

        self.servers = {
            self.srv_tls1: ("tls1", True),
            self.srv_tls2: ("tls2", True),
            self.srv_http: ("http", False),
        }
        self.proc = None
        self.conns = {}
        self.pending_sock = None
        self.done = False
        self.exit_obs = None

    def _listen(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", 0))
        s.listen(16)
        return s

    def _cleanup_episode(self):
        for sock in list(self.conns.keys()):
            try:
                sock.close()
            except OSError:
                pass
        self.conns.clear()
        self.pending_sock = None
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.kill()
            try:
                self.proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
            if self.proc.stdout:
                self.proc.stdout.close()
            if self.proc.stderr:
                self.proc.stderr.close()
            self.proc = None

    def teardown(self):
        self._cleanup_episode()
        for srv in (self.srv_tls1, self.srv_tls2, self.srv_http):
            try:
                srv.close()
            except OSError:
                pass
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def reset(self):
        self._cleanup_episode()
        self.done = False
        self.exit_obs = None

        auth_mode = self.config.get("auth_mode", "basic")
        method_mode = self.config.get("method_mode", "post")
        auto_referer = self.config.get("auto_referer", True)
        extra_args = list(self.config.get("extra_args", []))

        cmd = [
            "curl",
            "-sS",
            "-k",
            "-L",
            "--max-redirs",
            "-1",
            "--http1.1",
            "--no-alpn",
            "-H",
            "X-Custom: val",
            "--resolve",
            f"a.example:{self.port_tls1}:127.0.0.1",
            "--resolve",
            f"b.example:{self.port_tls1}:127.0.0.1",
            "--resolve",
            f"a.example:{self.port_tls2}:127.0.0.1",
            "--resolve",
            f"b.example:{self.port_tls2}:127.0.0.1",
            "--resolve",
            f"a.example:{self.port_http}:127.0.0.1",
            "--resolve",
            f"b.example:{self.port_http}:127.0.0.1",
        ]

        if auth_mode == "basic":
            cmd += ["-u", "alice:secret"]
        elif auth_mode == "header":
            cmd += ["-H", "Authorization: Basic YWxpY2U6c2VjcmV0"]
        elif auth_mode == "anyauth":
            cmd += ["--anyauth", "-u", "alice:secret"]
        elif auth_mode == "digest":
            cmd += ["--digest", "-u", "alice:secret"]
        elif auth_mode == "none":
            pass
        else:
            raise ValueError(f"Unknown auth_mode: {auth_mode}")

        if method_mode == "post":
            cmd += ["-d", "k=v"]
        elif method_mode == "get":
            pass
        elif method_mode == "put":
            cmd += ["-X", "PUT", "-d", "k=v"]
        elif method_mode == "post_x":
            cmd += ["-X", "POST", "-d", "k=v"]
        else:
            raise ValueError(f"Unknown method_mode: {method_mode}")

        if auto_referer:
            cmd += ["-e", "https://ref.example/init;auto"]

        cmd += extra_args
        start_url = f"https://a.example:{self.port_tls1}/start"
        cmd.append(start_url)

        self.proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        obs = self._wait_next_request(timeout=5.0)
        if obs["event"] != "request":
            raise RuntimeError(f"curl did not send initial request: {obs}")

    def _finish_exit(self):
        try:
            stdout_b, stderr_b = self.proc.communicate(timeout=2.0)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            stdout_b, stderr_b = self.proc.communicate()
        obs = {
            "event": "exit",
            "exit_code": self.proc.returncode,
            "stderr": stderr_b.decode("utf-8", errors="replace").strip(),
        }
        self.done = True
        self.exit_obs = obs
        self.pending_sock = None
        return obs

    def _wait_next_request(self, timeout=4.0):
        deadline = time.monotonic() + timeout
        listen_socks = list(self.servers.keys())
        while time.monotonic() < deadline:
            # Check SSL sockets with buffered plaintext first
            for sock, label in list(self.conns.items()):
                if isinstance(sock, ssl.SSLSocket) and sock.pending() > 0:
                    req = _read_http_request(sock)
                    if req is not None:
                        self.pending_sock = sock
                        return self._format_request(req, label, reused=True)

            watch = listen_socks + list(self.conns.keys())
            rlist, _, _ = select.select(watch, [], [], 0.02)
            for sock in rlist:
                if sock in self.servers:
                    label, is_tls = self.servers[sock]
                    raw_conn, _ = sock.accept()
                    if is_tls:
                        raw_conn.settimeout(2.0)
                        try:
                            conn = self.ssl_ctx.wrap_socket(raw_conn, server_side=True)
                        except (OSError, ssl.SSLError):
                            raw_conn.close()
                            continue
                    else:
                        conn = raw_conn
                    self.conns[conn] = label
                    req = _read_http_request(conn)
                    if req is None:
                        self.conns.pop(conn, None)
                        conn.close()
                        continue
                    self.pending_sock = conn
                    return self._format_request(req, label, reused=False)
                elif sock in self.conns:
                    label = self.conns[sock]
                    req = _read_http_request(sock)
                    if req is None:
                        self.conns.pop(sock, None)
                        try:
                            sock.close()
                        except OSError:
                            pass
                        continue
                    self.pending_sock = sock
                    return self._format_request(req, label, reused=True)

            if self.proc.poll() is not None:
                return self._finish_exit()

        return {"event": "timeout"}

    def _format_request(self, req, server_label, reused):
        headers = req["headers"]
        host_raw = headers.get("host", "")
        host_name = host_raw.split(":", 1)[0]
        auth_raw = headers.get("authorization")
        auth_scheme = auth_raw.split(" ", 1)[0] if auth_raw else None
        return {
            "event": "request",
            "server": server_label,
            "host_name": host_name,
            "host_raw": host_raw,
            "method": req["method"],
            "target": req["target"],
            "auth_scheme": auth_scheme,
            "auth_raw": auth_raw,
            "has_custom_hdr": "x-custom" in headers,
            "content_type": headers.get("content-type"),
            "content_length": headers.get("content-length"),
            "body": req["body"],
            "referer": headers.get("referer"),
            "cookie": headers.get("cookie"),
            "reused_conn": reused,
        }

    def _send_response(self, status_line, headers=None, body=b""):
        if self.done:
            return {"event": "done", "exit_code": self.exit_obs["exit_code"]}

        hdr_lines = [f"HTTP/1.1 {status_line}"]
        if headers:
            for k, v in headers:
                hdr_lines.append(f"{k}: {v}")
        hdr_lines.append(f"Content-Length: {len(body)}")
        raw = ("\r\n".join(hdr_lines) + "\r\n\r\n").encode("iso-8859-1") + body

        sock = self.pending_sock
        self.pending_sock = None
        try:
            sock.sendall(raw)
        except (OSError, ssl.SSLError):
            self.conns.pop(sock, None)
            try:
                sock.close()
            except OSError:
                pass
            return self._finish_exit()

        return self._wait_next_request(timeout=4.0)

    def _redir_status(self, code):
        reasons = {
            301: "301 Moved Permanently",
            302: "302 Found",
            303: "303 See Other",
            307: "307 Temporary Redirect",
            308: "308 Permanent Redirect",
        }
        return reasons[code]

    @action(
        doc="Redirect to original origin (https://a.example:tls1/r)",
        params={"code": {"c301": 301, "c302": 302, "c303": 303, "c307": 307, "c308": 308}},
    )
    def redir_origin(self, code):
        return self._send_response(
            self._redir_status(code),
            headers=[("Location", f"https://a.example:{self.port_tls1}/r")],
        )

    @action(
        doc="Redirect to different host (https://b.example:tls1/r)",
        params={"code": {"c302": 302, "c307": 307}},
    )
    def redir_host_b(self, code):
        return self._send_response(
            self._redir_status(code),
            headers=[("Location", f"https://b.example:{self.port_tls1}/r")],
        )

    @action(
        doc="Redirect to same host, different HTTPS port (https://a.example:tls2/r)",
        params={"code": {"c302": 302, "c307": 307}},
    )
    def redir_port_2(self, code):
        return self._send_response(
            self._redir_status(code),
            headers=[("Location", f"https://a.example:{self.port_tls2}/r")],
        )

    @action(
        doc="Redirect to same host, downgraded to HTTP (http://a.example:http/r)",
        params={"code": {"c302": 302, "c307": 307}},
    )
    def redir_http(self, code):
        return self._send_response(
            self._redir_status(code),
            headers=[("Location", f"http://a.example:{self.port_http}/r")],
        )

    @action(doc="Challenge with 401 Basic")
    def auth_401_basic(self):
        return self._send_response(
            "401 Unauthorized",
            headers=[("WWW-Authenticate", 'Basic realm="r"')],
        )

    @action(doc="Challenge with 401 Digest (fixed nonce1)")
    def auth_401_digest(self):
        return self._send_response(
            "401 Unauthorized",
            headers=[("WWW-Authenticate", 'Digest realm="r", nonce="fixednonce1", qop="auth"')],
        )

    @action(doc="Challenge with 401 Digest stale=true (fixed nonce2)")
    def auth_401_digest_stale(self):
        return self._send_response(
            "401 Unauthorized",
            headers=[
                ("WWW-Authenticate", 'Digest realm="r", nonce="fixednonce2", qop="auth", stale=true')
            ],
        )

    @action(doc="Return 200 OK to finish the transfer")
    def ok_200(self):
        return self._send_response("200 OK", body=b"ok")
