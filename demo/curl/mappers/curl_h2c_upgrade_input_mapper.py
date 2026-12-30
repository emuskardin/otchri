import select
import socket
import struct
import subprocess
import time

from otchri.input_mapper import InputMapper, action


CLIENT_PREFACE = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"

FTYPE_DATA = 0x0
FTYPE_HEADERS = 0x1
FTYPE_RST_STREAM = 0x3
FTYPE_SETTINGS = 0x4
FTYPE_PING = 0x6
FTYPE_GOAWAY = 0x7

FLAG_END_STREAM = 0x1
FLAG_ACK = 0x1
FLAG_END_HEADERS = 0x4


def _hpack_int(value, prefix_bits=7):
    max_first = (1 << prefix_bits) - 1
    if value < max_first:
        return bytes([value])
    out = bytearray([max_first])
    value -= max_first
    while value >= 128:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _hpack_str(s):
    b = s.encode("latin-1") if isinstance(s, str) else s
    return _hpack_int(len(b), 7) + b


def _encode_headers(pairs):
    out = bytearray()
    for name, val in pairs:
        out.append(0x00)
        out.extend(_hpack_str(name))
        out.extend(_hpack_str(val))
    return bytes(out)


def _build_frame(ftype, flags, stream_id, payload=b""):
    length = len(payload)
    hdr = bytes([(length >> 16) & 0xFF, (length >> 8) & 0xFF, length & 0xFF])
    hdr += struct.pack("!BBI", ftype, flags, stream_id & 0x7FFFFFFF)
    return hdr + payload


class CurlH2cUpgradeInputMapper(InputMapper):
    """Drives curl -L --http2 over plain HTTP (h2c Upgrade + redirects + h2 frames)."""

    def setup(self):
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(16)
        self.port = self.srv.getsockname()[1]

        self.proc = None
        self.conn = None
        self.buf = b""
        self.mode = "http1"  # "http1" or "h2"
        self.stream_id = 1
        self.done = False
        self.exit_obs = None
        self.ping_seq = 0

    def _cleanup(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except OSError:
                pass
            self.conn = None
        self.buf = b""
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
        self._cleanup()
        try:
            self.srv.close()
        except OSError:
            pass

    def _pop_frames(self):
        frames = []
        while len(self.buf) >= 9:
            length = (self.buf[0] << 16) | (self.buf[1] << 8) | self.buf[2]
            if len(self.buf) < 9 + length:
                break
            ftype = self.buf[3]
            flags = self.buf[4]
            sid = struct.unpack("!I", self.buf[5:9])[0] & 0x7FFFFFFF
            payload = self.buf[9 : 9 + length]
            self.buf = self.buf[9 + length :]
            frames.append((ftype, flags, sid, payload))
        return frames

    def _parse_h1_request(self, raw_head):
        lines = raw_head.decode("iso-8859-1").split("\r\n")
        parts = lines[0].split(" ", 2)
        method = parts[0] if len(parts) > 0 else ""
        target = parts[1] if len(parts) > 1 else ""
        hdrs = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                hdrs[k.strip().lower()] = v.strip()
        return {
            "event": "h1_request",
            "method": method,
            "target": target,
            "upgrade": hdrs.get("upgrade"),
            "connection": hdrs.get("connection"),
            "has_h2_settings": "http2-settings" in hdrs,
        }

    def _finish_exit(self):
        try:
            stdout_b, stderr_b = self.proc.communicate(timeout=2.0)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            stdout_b, stderr_b = self.proc.communicate()
        obs = {
            "event": "exit",
            "exit_code": self.proc.returncode,
            "body": stdout_b.decode("latin-1"),
            "stderr": stderr_b.decode("utf-8", errors="replace").strip(),
        }
        self.done = True
        self.exit_obs = obs
        return obs

    def _wait_h1_request(self, timeout=2.0, allow_new_conn=True):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if b"\r\n\r\n" in self.buf:
                head, rest = self.buf.split(b"\r\n\r\n", 1)
                self.buf = rest
                self.mode = "http1"
                return self._parse_h1_request(head)

            watch = ([self.srv] if allow_new_conn else []) + ([self.conn] if self.conn else [])
            rlist, _, _ = select.select(watch, [], [], 0.01)
            if self.srv in rlist:
                if self.conn:
                    try:
                        self.conn.close()
                    except OSError:
                        pass
                self.conn, _ = self.srv.accept()
                self.conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.buf = b""
                self.mode = "http1"
                continue
            if self.conn in rlist:
                try:
                    chunk = self.conn.recv(8192)
                except OSError:
                    chunk = b""
                if not chunk:
                    try:
                        self.conn.close()
                    except OSError:
                        pass
                    self.conn = None
                    # Give curl a moment to open a new connection if retrying
                    r2, _, _ = select.select([self.srv], [], [], 0.02)
                    if self.srv in r2:
                        self.conn, _ = self.srv.accept()
                        self.conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                        self.buf = b""
                        self.mode = "http1"
                        continue
                    return self._finish_exit()
                self.buf += chunk
            if self.proc.poll() is not None and not self.buf:
                return self._finish_exit()
        self.done = True
        self.exit_obs = {"exit_code": None}
        return {"event": "hung"}

    def _wait_h2_activity(self, expect_preface=False, timeout=0.5):
        deadline = time.monotonic() + timeout
        preface_done = not expect_preface
        got_client_settings = False
        got_settings_ack = False
        while time.monotonic() < deadline:
            if not preface_done and len(self.buf) >= len(CLIENT_PREFACE):
                if self.buf.startswith(CLIENT_PREFACE):
                    self.buf = self.buf[len(CLIENT_PREFACE) :]
                    preface_done = True
                else:
                    # Not HTTP/2 preface!
                    return {"event": "non_h2_data", "sample": self.buf[:32].decode("latin-1", errors="replace")}

            if preface_done:
                for ftype, flags, sid, payload in self._pop_frames():
                    if ftype == FTYPE_SETTINGS:
                        if flags & FLAG_ACK:
                            got_settings_ack = True
                        else:
                            got_client_settings = True
                            try:
                                self.conn.sendall(_build_frame(FTYPE_SETTINGS, FLAG_ACK, 0, b""))
                            except OSError:
                                return self._finish_exit()
                    elif ftype == FTYPE_HEADERS:
                        self.stream_id = sid
                        return {"event": "h2_request", "stream_id": sid, "reused_h2": True}
                    elif ftype == FTYPE_GOAWAY:
                        pass
                if expect_preface and got_client_settings and got_settings_ack:
                    self.mode = "h2"
                    self.stream_id = 1
                    return {"event": "upgraded_h2", "stream_id": 1}

            watch = [self.srv] + ([self.conn] if self.conn else [])
            rlist, _, _ = select.select(watch, [], [], 0.01)
            if self.srv in rlist:
                if self.conn:
                    try:
                        self.conn.close()
                    except OSError:
                        pass
                self.conn, _ = self.srv.accept()
                self.conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.buf = b""
                self.mode = "http1"
                return self._wait_h1_request(timeout=1.0, allow_new_conn=False)
            if self.conn in rlist:
                try:
                    chunk = self.conn.recv(8192)
                except OSError:
                    chunk = b""
                if not chunk:
                    try:
                        self.conn.close()
                    except OSError:
                        pass
                    self.conn = None
                    r2, _, _ = select.select([self.srv], [], [], 0.02)
                    if self.srv in r2:
                        self.conn, _ = self.srv.accept()
                        self.conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                        self.buf = b""
                        self.mode = "http1"
                        return self._wait_h1_request(timeout=1.0, allow_new_conn=False)
                    return self._finish_exit()
                self.buf += chunk
            if self.proc.poll() is not None:
                return self._finish_exit()

        self.done = True
        self.exit_obs = {"exit_code": None}
        return {"event": "hung"}

    def reset(self):
        self._cleanup()
        self.done = False
        self.exit_obs = None
        self.mode = "http1"
        self.stream_id = 1
        self.ping_seq = 0

        cmd = [
            "curl",
            "-sS",
            "-L",
            "--max-redirs",
            "-1",
            "--http2",
            f"http://127.0.0.1:{self.port}/start",
        ]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        obs = self._wait_h1_request(timeout=4.0)
        if obs.get("event") != "h1_request":
            raise RuntimeError(f"Expected initial h1 request, got {obs}")

    def _send_raw(self, data):
        try:
            self.conn.sendall(data)
            return True
        except OSError:
            return False

    @action(doc="Send HTTP/1.1 101 Switching Protocols (Upgrade: h2c) + server SETTINGS")
    def upgrade_101_h2c(self):
        if self.done:
            return {"event": "done"}
        if self.mode != "http1":
            return {"event": "not_h1"}
        resp = (
            b"HTTP/1.1 101 Switching Protocols\r\n"
            b"Connection: Upgrade\r\n"
            b"Upgrade: h2c\r\n\r\n"
        ) + _build_frame(FTYPE_SETTINGS, 0, 0, b"")
        if not self._send_raw(resp):
            return self._finish_exit()
        return self._wait_h2_activity(expect_preface=True, timeout=0.5)

    @action(doc="Send HTTP/1.1 101 Switching Protocols with WRONG protocol (Upgrade: foo)")
    def upgrade_101_wrong(self):
        if self.done:
            return {"event": "done"}
        if self.mode != "http1":
            return {"event": "not_h1"}
        resp = (
            b"HTTP/1.1 101 Switching Protocols\r\n"
            b"Connection: Upgrade\r\n"
            b"Upgrade: foo\r\n\r\n"
        ) + _build_frame(FTYPE_SETTINGS, 0, 0, b"")
        if not self._send_raw(resp):
            return self._finish_exit()
        return self._wait_h2_activity(expect_preface=True, timeout=0.3)

    @action(doc="Send HTTP/1.1 302 redirect to same origin")
    def h1_redir_302(self):
        if self.done:
            return {"event": "done"}
        if self.mode != "http1":
            return {"event": "not_h1"}
        resp = (
            f"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:{self.port}/r\r\nContent-Length: 0\r\n\r\n"
        ).encode("iso-8859-1")
        if not self._send_raw(resp):
            return self._finish_exit()
        return self._wait_h1_request(timeout=0.5)

    @action(doc="Send HTTP/1.1 200 OK (declining upgrade)")
    def h1_ok_200(self):
        if self.done:
            return {"event": "done"}
        if self.mode != "http1":
            return {"event": "not_h1"}
        if not self._send_raw(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nh1"):
            return self._finish_exit()
        return self._finish_exit()

    @action(doc="Send HTTP/2 302 redirect HEADERS on current stream")
    def h2_redir_302(self):
        if self.done:
            return {"event": "done"}
        if self.mode != "h2":
            return {"event": "not_h2"}
        payload = _encode_headers([(":status", "302"), ("location", f"http://127.0.0.1:{self.port}/r")])
        if not self._send_raw(_build_frame(FTYPE_HEADERS, FLAG_END_HEADERS | FLAG_END_STREAM, self.stream_id, payload)):
            return self._finish_exit()
        return self._wait_h2_activity(expect_preface=False, timeout=0.5)

    @action(doc="Send HTTP/2 200 OK HEADERS + END_STREAM on current stream")
    def h2_ok_200(self):
        if self.done:
            return {"event": "done"}
        if self.mode != "h2":
            return {"event": "not_h2"}
        payload = _encode_headers([(":status", "200")])
        if not self._send_raw(_build_frame(FTYPE_HEADERS, FLAG_END_HEADERS | FLAG_END_STREAM, self.stream_id, payload)):
            return self._finish_exit()
        return self._finish_exit()

    @action(doc="Send HTTP/2 GOAWAY(last_stream_id=0, NO_ERROR)")
    def h2_goaway_zero(self):
        if self.done:
            return {"event": "done"}
        if self.mode != "h2":
            return {"event": "not_h2"}
        if not self._send_raw(_build_frame(FTYPE_GOAWAY, 0, 0, struct.pack("!II", 0, 0x0))):
            return self._finish_exit()
        return self._wait_h2_activity(expect_preface=False, timeout=0.5)

    @action(doc="Send HTTP/2 RST_STREAM(HTTP_1_1_REQUIRED)")
    def h2_rst_http11(self):
        if self.done:
            return {"event": "done"}
        if self.mode != "h2":
            return {"event": "not_h2"}
        if not self._send_raw(_build_frame(FTYPE_RST_STREAM, 0, self.stream_id, struct.pack("!I", 0xD))):
            return self._finish_exit()
        return self._wait_h2_activity(expect_preface=False, timeout=0.5)
