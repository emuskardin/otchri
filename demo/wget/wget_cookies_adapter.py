import os
import shutil
import socket
import subprocess
import tempfile
import threading

from otchri.adapter import Adapter, action


class WgetHttpCookies(Adapter):
    """Drives GNU Wget cookie jar (--load-cookies / --save-cookies / --keep-session-cookies) over HTTP."""

    def setup(self):
        self.tmpdir = tempfile.mkdtemp(prefix=f"wget_cookies_w{self.worker}_")
        self.jar_path = os.path.join(self.tmpdir, "cookies.txt")
        self.out_path = os.path.join(self.tmpdir, "out")
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]

    def teardown(self):
        try:
            self.sock.close()
        except OSError:
            pass
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def reset(self):
        for p in (self.jar_path, self.out_path):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def _request(self, path, set_cookie=None):
        seen = {}
        err_holder = []

        def _serve():
            try:
                self.sock.settimeout(3.0)
                conn, _ = self.sock.accept()
                conn.settimeout(2.0)
                buf = b""
                while b"\r\n\r\n" not in buf:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                lines = buf.decode("latin-1", errors="replace").split("\r\n")
                headers = {}
                for line in lines[1:]:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        headers[k.strip().lower()] = v.strip()
                seen["req_line"] = lines[0] if lines else ""
                seen["cookie"] = headers.get("cookie")
                sc_hdr = f"Set-Cookie: {set_cookie}\r\n" if set_cookie else ""
                resp = (
                    "HTTP/1.1 200 OK\r\n"
                    f"{sc_hdr}"
                    "Content-Length: 2\r\n"
                    "Connection: close\r\n\r\nok"
                ).encode("latin-1")
                conn.sendall(resp)
                conn.close()
            except Exception as exc:
                err_holder.append(str(exc))

        t = threading.Thread(target=_serve, daemon=True)
        t.start()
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
            "--timeout=2",
            "--keep-session-cookies",
            "--save-cookies",
            self.jar_path,
        ]
        if os.path.exists(self.jar_path):
            cmd.extend(["--load-cookies", self.jar_path])
        cmd.append(f"http://127.0.0.1:{self.port}{path}")
        p = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=5)
        t.join(timeout=3.0)

        jar_entries = []
        if os.path.exists(self.jar_path):
            with open(self.jar_path, encoding="latin-1") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        parts = line.split("\t")
                        if len(parts) >= 7:
                            jar_entries.append(
                                {
                                    "path": parts[2],
                                    "secure": parts[3],
                                    "name": parts[5],
                                    "value": parts[6],
                                }
                            )
        return {
            "exit_code": p.returncode,
            "path": path,
            "cookie_sent": seen.get("cookie"),
            "jar_entries": jar_entries,
            "server_error": err_holder[0] if err_holder else None,
        }

    @action(doc="GET /a with Set-Cookie: k=v1; Path=/a")
    def set_path_a(self):
        return self._request("/a", "k=v1; Path=/a")

    @action(doc="GET /a with Set-Cookie: k=v2; Path=/a; Expires=1970; Max-Age=3600 (Max-Age must win per RFC 6265 §5.3)")
    def set_maxage_vs_exp(self):
        return self._request("/a", "k=v2; Path=/a; Expires=Thu, 01 Jan 1970 00:00:00 GMT; Max-Age=3600")

    @action(doc="GET /a/page with Set-Cookie: k=v3; Path=other (relative Path must use default-path /a per RFC 6265 §5.2.4)")
    def set_rel_path(self):
        return self._request("/a/page", "k=v3; Path=other")

    @action(doc="GET /a with Set-Cookie: k=sec; Path=/a; Secure")
    def set_secure(self):
        return self._request("/a", "k=sec; Path=/a; Secure")

    @action(doc="GET /a with Set-Cookie: k=del; Path=/a; Max-Age=0; Expires=2038")
    def expire_maxage0(self):
        return self._request("/a", "k=del; Path=/a; Max-Age=0; Expires=Fri, 01 Jan 2038 00:00:00 GMT")

    @action(doc="GET /a/sub (path-matches Path=/a)")
    def get_a_sub(self):
        return self._request("/a/sub")

    @action(doc="GET /ab (does NOT path-match Path=/a per RFC 6265 §5.1.4)")
    def get_ab(self):
        return self._request("/ab")
