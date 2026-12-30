from email.utils import parsedate_to_datetime
import os
import shutil
import socket
import subprocess
import tempfile
import threading

from otchri.input_mapper import InputMapper, action

V1_BODY = b"AAAAA11111"
V1_LM = "Mon, 01 Jan 2024 00:00:00 GMT"
V1_DT = parsedate_to_datetime(V1_LM)

V2_BODY = b"BBBBB22222"
V2_LM = "Tue, 02 Jan 2024 00:00:00 GMT"
V2_DT = parsedate_to_datetime(V2_LM)

SHORT_BODY = b"SHORT"
SHORT_LM = "Tue, 02 Jan 2024 00:00:00 GMT"
SHORT_DT = parsedate_to_datetime(SHORT_LM)


def _parse_headers(raw_req):
    lines = raw_req.split("\r\n")
    method = lines[0].split(" ")[0] if lines else ""
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return method, headers


def _parse_range_start(range_hdr):
    if not range_hdr or not range_hdr.startswith("bytes="):
        return None
    spec = range_hdr[len("bytes="):].split(",", 1)[0].strip()
    start_str = spec.split("-", 1)[0].strip()
    return int(start_str) if start_str.isdigit() else None


def _ims_not_modified(ims_hdr, lm_dt):
    if not ims_hdr:
        return False
    try:
        ims_dt = parsedate_to_datetime(ims_hdr)
    except (TypeError, ValueError):
        return False
    return ims_dt >= lm_dt


class WgetHttpResume(InputMapper):
    """Drives repeated GNU Wget -c / -N downloads against RFC 9110 compliant HTTP servers."""

    def setup(self):
        self.tmpdir = tempfile.mkdtemp(prefix=f"wget_resume_w{self.worker}_")
        self.fpath = os.path.join(self.tmpdir, "file.txt")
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
        for name in os.listdir(self.tmpdir):
            try:
                os.remove(os.path.join(self.tmpdir, name))
            except OSError:
                pass

    def _run_wget(self, flags, handler, expected_body):
        req_info = {}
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
                raw_req = buf.decode("latin-1", errors="replace")
                method, headers = _parse_headers(raw_req)
                req_info["method"] = method
                req_info["range"] = headers.get("range")
                req_info["has_ims"] = "if-modified-since" in headers
                status_label, resp_bytes = handler(method, headers)
                req_info["status_sent"] = status_label
                conn.sendall(resp_bytes)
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
            "--tries=1",
            "--timeout=2",
            "-P",
            self.tmpdir,
        ] + flags + [f"http://127.0.0.1:{self.port}/file.txt"]
        p = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=5)
        t.join(timeout=3.0)

        files = sorted(os.listdir(self.tmpdir))
        content = None
        if os.path.exists(self.fpath):
            with open(self.fpath, "rb") as f:
                content = f.read().decode("latin-1", errors="replace")
        expected_str = expected_body.decode("latin-1")
        return {
            "exit_code": p.returncode,
            "method": req_info.get("method"),
            "range": req_info.get("range"),
            "has_ims": req_info.get("has_ims", False),
            "status_sent": req_info.get("status_sent"),
            "files": files,
            "content": content,
            "expected": expected_str,
            "matches_expected": content == expected_str,
            "server_error": err_holder[0] if err_holder else None,
        }

    @action(doc="wget -N: server sends 200 OK for V1 (CL=10) but drops connection after 5 bytes 'AAAAA'")
    def fetch_v1_trunc(self):
        def h(method, headers):
            resp = (
                "HTTP/1.1 200 OK\r\n"
                f"Content-Length: {len(V1_BODY)}\r\n"
                f"Last-Modified: {V1_LM}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("latin-1") + V1_BODY[:5]
            return "200_trunc", resp

        return self._run_wget(["-N"], h, V1_BODY)

    @action(doc="wget -N: RFC 9110 conditional server serving V1 (304 if IMS>=T1 else 200)")
    def fetch_v1_ts(self):
        def h(method, headers):
            if _ims_not_modified(headers.get("if-modified-since"), V1_DT):
                resp = (
                    "HTTP/1.1 304 Not Modified\r\n"
                    f"Last-Modified: {V1_LM}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("latin-1")
                return "304", resp
            resp = (
                "HTTP/1.1 200 OK\r\n"
                f"Content-Length: {len(V1_BODY)}\r\n"
                f"Last-Modified: {V1_LM}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("latin-1") + V1_BODY
            return "200", resp

        return self._run_wget(["-N"], h, V1_BODY)

    @action(doc="wget -c: RFC 9110 Range server serving V1 (206 / 416 / 200)")
    def cont_v1_range(self):
        def h(method, headers):
            start = _parse_range_start(headers.get("range"))
            if start is not None:
                if start >= len(V1_BODY):
                    resp = (
                        "HTTP/1.1 416 Range Not Satisfiable\r\n"
                        f"Content-Range: bytes */{len(V1_BODY)}\r\n"
                        "Content-Length: 0\r\n"
                        "Connection: close\r\n\r\n"
                    ).encode("latin-1")
                    return "416", resp
                part = V1_BODY[start:]
                resp = (
                    "HTTP/1.1 206 Partial Content\r\n"
                    f"Content-Range: bytes {start}-{len(V1_BODY) - 1}/{len(V1_BODY)}\r\n"
                    f"Content-Length: {len(part)}\r\n"
                    f"Last-Modified: {V1_LM}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("latin-1") + part
                return "206", resp
            resp = (
                "HTTP/1.1 200 OK\r\n"
                f"Content-Length: {len(V1_BODY)}\r\n"
                f"Last-Modified: {V1_LM}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("latin-1") + V1_BODY
            return "200", resp

        return self._run_wget(["-c"], h, V1_BODY)

    @action(doc="wget -c: RFC 9110 server serving V2 that ignores Range and returns 200 OK")
    def cont_v2_200(self):
        def h(method, headers):
            resp = (
                "HTTP/1.1 200 OK\r\n"
                f"Content-Length: {len(V2_BODY)}\r\n"
                f"Last-Modified: {V2_LM}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("latin-1") + V2_BODY
            return "200", resp

        return self._run_wget(["-c"], h, V2_BODY)

    @action(doc="wget -c: RFC 9110 Range server serving SHORT ('SHORT', 5 bytes)")
    def cont_short_range(self):
        def h(method, headers):
            start = _parse_range_start(headers.get("range"))
            if start is not None:
                if start >= len(SHORT_BODY):
                    resp = (
                        "HTTP/1.1 416 Range Not Satisfiable\r\n"
                        f"Content-Range: bytes */{len(SHORT_BODY)}\r\n"
                        "Content-Length: 0\r\n"
                        "Connection: close\r\n\r\n"
                    ).encode("latin-1")
                    return "416", resp
                part = SHORT_BODY[start:]
                resp = (
                    "HTTP/1.1 206 Partial Content\r\n"
                    f"Content-Range: bytes {start}-{len(SHORT_BODY) - 1}/{len(SHORT_BODY)}\r\n"
                    f"Content-Length: {len(part)}\r\n"
                    f"Last-Modified: {SHORT_LM}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("latin-1") + part
                return "206", resp
            resp = (
                "HTTP/1.1 200 OK\r\n"
                f"Content-Length: {len(SHORT_BODY)}\r\n"
                f"Last-Modified: {SHORT_LM}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("latin-1") + SHORT_BODY
            return "200", resp

        return self._run_wget(["-c"], h, SHORT_BODY)

    @action(doc="wget -c: RFC 9110 server serving SHORT ignoring Range and returning 200 OK")
    def cont_short_200(self):
        def h(method, headers):
            resp = (
                "HTTP/1.1 200 OK\r\n"
                f"Content-Length: {len(SHORT_BODY)}\r\n"
                f"Last-Modified: {SHORT_LM}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("latin-1") + SHORT_BODY
            return "200", resp

        return self._run_wget(["-c"], h, SHORT_BODY)

    @action(doc="wget -c -N: RFC 9110 conditional+Range server serving V1 (IMS before Range)")
    def cont_ts_v1(self):
        def h(method, headers):
            if _ims_not_modified(headers.get("if-modified-since"), V1_DT):
                resp = (
                    "HTTP/1.1 304 Not Modified\r\n"
                    f"Last-Modified: {V1_LM}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("latin-1")
                return "304", resp
            start = _parse_range_start(headers.get("range"))
            if start is not None:
                if start >= len(V1_BODY):
                    resp = (
                        "HTTP/1.1 416 Range Not Satisfiable\r\n"
                        f"Content-Range: bytes */{len(V1_BODY)}\r\n"
                        "Content-Length: 0\r\n"
                        "Connection: close\r\n\r\n"
                    ).encode("latin-1")
                    return "416", resp
                part = V1_BODY[start:]
                resp = (
                    "HTTP/1.1 206 Partial Content\r\n"
                    f"Content-Range: bytes {start}-{len(V1_BODY) - 1}/{len(V1_BODY)}\r\n"
                    f"Content-Length: {len(part)}\r\n"
                    f"Last-Modified: {V1_LM}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("latin-1") + part
                return "206", resp
            resp = (
                "HTTP/1.1 200 OK\r\n"
                f"Content-Length: {len(V1_BODY)}\r\n"
                f"Last-Modified: {V1_LM}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("latin-1") + V1_BODY
            return "200", resp

        return self._run_wget(["-c", "-N"], h, V1_BODY)
