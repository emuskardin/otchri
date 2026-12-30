import os
import select
import shutil
import socket
import ssl
import struct
import subprocess
import tempfile
import time

from otchri.input_mapper import InputMapper, action


CLIENT_PREFACE = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"

FTYPE_DATA = 0x0
FTYPE_HEADERS = 0x1
FTYPE_RST_STREAM = 0x3
FTYPE_SETTINGS = 0x4
FTYPE_PUSH_PROMISE = 0x5
FTYPE_PING = 0x6
FTYPE_GOAWAY = 0x7
FTYPE_WINDOW_UPDATE = 0x8
FTYPE_CONTINUATION = 0x9

FLAG_END_STREAM = 0x1
FLAG_ACK = 0x1
FLAG_END_HEADERS = 0x4

FTYPE_NAMES = {
    0x0: "DATA",
    0x1: "HEADERS",
    0x2: "PRIORITY",
    0x3: "RST_STREAM",
    0x4: "SETTINGS",
    0x5: "PUSH_PROMISE",
    0x6: "PING",
    0x7: "GOAWAY",
    0x8: "WINDOW_UPDATE",
    0x9: "CONTINUATION",
}

ERR_NAMES = {
    0x0: "NO_ERROR",
    0x1: "PROTOCOL_ERROR",
    0x2: "INTERNAL_ERROR",
    0x3: "FLOW_CONTROL_ERROR",
    0x4: "SETTINGS_TIMEOUT",
    0x5: "STREAM_CLOSED",
    0x6: "FRAME_SIZE_ERROR",
    0x7: "REFUSED_STREAM",
    0x8: "CANCEL",
    0x9: "COMPRESSION_ERROR",
    0xA: "CONNECT_ERROR",
    0xB: "ENHANCE_YOUR_CALM",
    0xC: "INADEQUATE_SECURITY",
    0xD: "HTTP_1_1_REQUIRED",
}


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


def _parse_frame_summary(ftype, flags, stream_id, payload):
    name = FTYPE_NAMES.get(ftype, f"UNK({ftype})")
    info = {"type": name, "flags": flags, "stream": stream_id}
    if ftype == FTYPE_RST_STREAM and len(payload) >= 4:
        code = struct.unpack("!I", payload[:4])[0]
        info["error"] = ERR_NAMES.get(code, f"0x{code:x}")
    elif ftype == FTYPE_GOAWAY and len(payload) >= 8:
        last_sid, code = struct.unpack("!II", payload[:8])
        info["last_stream_id"] = last_sid & 0x7FFFFFFF
        info["error"] = ERR_NAMES.get(code, f"0x{code:x}")
    return info


EDGE_CASES = [
    "ping_bad_len",
    "settings_stream1",
    "winupd_zero",
    "unexpected_cont",
    "unknown_frame",
    "unknown_frame_stream",
    "hdr_ctl_nul",
    "hdr_ctl_cr",
    "hdr_lead_space",
    "hdr_trail_space",
    "hdr_empty_name",
    "hdr_status_099",
    "hdr_status_600",
    "hdr_te_trailers",
    "hdr_transfer_enc",
]


class CurlH2ConnInputMapper(InputMapper):
    """Drives curl HTTP/2 (TLS ALPN h2 or prior-knowledge, GET or POST) for connection/retry/edge tests."""

    def setup(self):
        self.tmpdir = tempfile.mkdtemp(prefix=f"otchri_h2c_w{self.worker}_")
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
        self.ssl_ctx.set_alpn_protocols(["h2", "http/1.1"])

        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(16)
        self.port = self.srv.getsockname()[1]

        self.proc = None
        self.conn = None
        self.buf = b""
        self.stream_id = 1
        self.conn_count = 0
        self.last_alpn = None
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
        shutil.rmtree(self.tmpdir, ignore_errors=True)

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

    def _read_available(self, timeout=0.02):
        frames = self._pop_frames()
        if frames:
            return frames, False
        if self.conn is None:
            return [], True
        has_pending = isinstance(self.conn, ssl.SSLSocket) and self.conn.pending() > 0
        if not has_pending:
            rlist, _, _ = select.select([self.conn], [], [], timeout)
            if not rlist:
                return [], False
        try:
            chunk = self.conn.recv(8192)
        except ssl.SSLWantReadError:
            return [], False
        except (ConnectionResetError, BrokenPipeError, OSError, ssl.SSLError):
            return [], True
        if not chunk:
            return [], True
        self.buf += chunk
        return self._pop_frames(), False

    def _accept_conn(self, timeout=4.0):
        deadline = time.monotonic() + timeout
        self.srv.settimeout(timeout)
        raw_conn, _ = self.srv.accept()
        raw_conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        use_tls = self.config.get("tls", True)
        if use_tls:
            raw_conn.settimeout(2.0)
            conn = self.ssl_ctx.wrap_socket(raw_conn, server_side=True)
            self.last_alpn = conn.selected_alpn_protocol()
        else:
            conn = raw_conn
            self.last_alpn = "h2c-prior"
        self.conn = conn
        self.buf = b""
        self.conn_count += 1

        if self.last_alpn == "http/1.1":
            # curl fell back to HTTP/1.1! Read HTTP/1.1 request and respond 200 OK
            conn.settimeout(2.0)
            req = b""
            while b"\r\n\r\n" not in req:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                req += chunk
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\nConnection: close\r\n\r\nh1ok")
            return "http1_fallback"

        while len(self.buf) < len(CLIENT_PREFACE):
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise RuntimeError("Timeout waiting for HTTP/2 client preface")
            conn.settimeout(rem)
            chunk = conn.recv(4096)
            if not chunk:
                raise RuntimeError("EOF before HTTP/2 client preface")
            self.buf += chunk
        if not self.buf.startswith(CLIENT_PREFACE):
            # Could be HTTP/1.1 request without ALPN
            if self.buf.startswith((b"GET ", b"POST ")):
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\nConnection: close\r\n\r\nh1ok")
                return "http1_fallback"
            raise RuntimeError(f"Invalid HTTP/2 preface: {self.buf[:24]!r}")
        self.buf = self.buf[len(CLIENT_PREFACE) :]

        conn.sendall(_build_frame(FTYPE_SETTINGS, 0, 0, b""))

        got_headers = False
        got_settings_ack = False
        req_stream = 1
        while not (got_headers and got_settings_ack):
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            frames, eof = self._read_available(timeout=min(0.1, rem))
            for ftype, flags, sid, payload in frames:
                if ftype == FTYPE_SETTINGS:
                    if flags & FLAG_ACK:
                        got_settings_ack = True
                    else:
                        conn.sendall(_build_frame(FTYPE_SETTINGS, FLAG_ACK, 0, b""))
                elif ftype == FTYPE_HEADERS:
                    got_headers = True
                    req_stream = sid
            if eof:
                break
        self.stream_id = req_stream
        return "h2" if got_headers else "failed"

    def reset(self):
        self._cleanup()
        self.done = False
        self.exit_obs = None
        self.conn_count = 0
        self.ping_seq = 0
        self.last_alpn = None

        use_tls = self.config.get("tls", True)
        method = self.config.get("method", "post")
        cmd = ["curl", "-sS", "-k"]
        if use_tls:
            cmd += ["--http2", "--resolve", f"a.example:{self.port}:127.0.0.1"]
            url = f"https://a.example:{self.port}/a"
        else:
            cmd += ["--http2-prior-knowledge"]
            url = f"http://127.0.0.1:{self.port}/a"
        if method == "post":
            cmd += ["-d", "k=v"]
        cmd.append(url)

        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        res = self._accept_conn(timeout=4.0)
        if res != "h2":
            raise RuntimeError(f"Initial h2 handshake failed: {res}")

    def _finish_exit(self, seen):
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
            "frames": seen,
            "conns": self.conn_count,
            "alpn": self.last_alpn,
        }
        self.done = True
        self.exit_obs = obs
        return obs

    def _handle_reconnect(self, seen):
        if self.conn:
            try:
                self.conn.close()
            except OSError:
                pass
            self.conn = None
        res = self._accept_conn(timeout=2.0)
        if res == "http1_fallback":
            obs = self._finish_exit(seen)
            obs["event"] = "http1_fallback"
            return obs
        return {
            "event": "reconnected",
            "frames": seen,
            "conns": self.conn_count,
            "stream_id": self.stream_id,
            "alpn": self.last_alpn,
        }

    def _send_and_observe(self, raw_bytes):
        if self.done:
            return {"event": "done", "exit_code": self.exit_obs["exit_code"]}

        try:
            self.conn.sendall(raw_bytes)
        except (BrokenPipeError, ConnectionResetError, OSError, ssl.SSLError):
            return self._finish_exit([])

        seen = []
        phase1_end = time.monotonic() + 0.015
        eof = False
        while time.monotonic() < phase1_end:
            watch = [self.srv] + ([self.conn] if self.conn else [])
            rlist, _, _ = select.select(watch, [], [], 0.005)
            if self.srv in rlist:
                return self._handle_reconnect(seen)
            if self.conn in rlist or (isinstance(self.conn, ssl.SSLSocket) and self.conn.pending() > 0):
                frames, is_eof = self._read_available(timeout=0.0)
                for ftype, flags, sid, payload in frames:
                    seen.append(_parse_frame_summary(ftype, flags, sid, payload))
                if is_eof:
                    eof = True
                    break
            if self.proc.poll() is not None:
                eof = True
                break

        if eof or self.proc.poll() is not None:
            rlist, _, _ = select.select([self.srv], [], [], 0.02)
            if self.srv in rlist:
                return self._handle_reconnect(seen)
            return self._finish_exit(seen)

        self.ping_seq += 1
        opaque = f"P{self.ping_seq:07d}".encode("ascii")
        try:
            self.conn.sendall(_build_frame(FTYPE_PING, 0, 0, opaque))
        except (BrokenPipeError, ConnectionResetError, OSError, ssl.SSLError):
            return self._finish_exit(seen)

        deadline = time.monotonic() + 0.15
        while time.monotonic() < deadline:
            watch = [self.srv] + ([self.conn] if self.conn else [])
            rlist, _, _ = select.select(watch, [], [], 0.01)
            if self.srv in rlist:
                return self._handle_reconnect(seen)
            if self.conn in rlist or (isinstance(self.conn, ssl.SSLSocket) and self.conn.pending() > 0):
                frames, is_eof = self._read_available(timeout=0.0)
                for ftype, flags, sid, payload in frames:
                    if ftype == FTYPE_PING and (flags & FLAG_ACK) and payload == opaque:
                        return {"event": "alive", "frames": seen, "conns": self.conn_count}
                    seen.append(_parse_frame_summary(ftype, flags, sid, payload))
                if is_eof:
                    rlist2, _, _ = select.select([self.srv], [], [], 0.02)
                    if self.srv in rlist2:
                        return self._handle_reconnect(seen)
                    return self._finish_exit(seen)
            if self.proc.poll() is not None:
                return self._finish_exit(seen)

        self.done = True
        self.exit_obs = {"exit_code": None}
        return {"event": "hung", "frames": seen, "conns": self.conn_count}

    @action(doc="Send 200 OK HEADERS (no END_STREAM)")
    def hdr_200(self):
        return self._send_and_observe(
            _build_frame(FTYPE_HEADERS, FLAG_END_HEADERS, self.stream_id, _encode_headers([(":status", "200")]))
        )

    @action(doc="Send final DATA '!' with END_STREAM")
    def data_end(self):
        return self._send_and_observe(_build_frame(FTYPE_DATA, FLAG_END_STREAM, self.stream_id, b"!"))

    @action(doc="Send GOAWAY(last_stream_id=0, NO_ERROR)")
    def goaway_zero(self):
        return self._send_and_observe(_build_frame(FTYPE_GOAWAY, 0, 0, struct.pack("!II", 0, 0x0)))

    @action(doc="Send graceful GOAWAY(last_stream_id=1, NO_ERROR)")
    def goaway_one(self):
        return self._send_and_observe(_build_frame(FTYPE_GOAWAY, 0, 0, struct.pack("!II", 1, 0x0)))

    @action(doc="Send RST_STREAM(REFUSED_STREAM)")
    def rst_refused(self):
        return self._send_and_observe(_build_frame(FTYPE_RST_STREAM, 0, self.stream_id, struct.pack("!I", 0x7)))

    @action(doc="Send RST_STREAM(INTERNAL_ERROR)")
    def rst_internal(self):
        return self._send_and_observe(_build_frame(FTYPE_RST_STREAM, 0, self.stream_id, struct.pack("!I", 0x2)))

    @action(doc="Send RST_STREAM(HTTP_1_1_REQUIRED)")
    def rst_http11(self):
        return self._send_and_observe(_build_frame(FTYPE_RST_STREAM, 0, self.stream_id, struct.pack("!I", 0xD)))

    @action(
        doc="Send RFC 9113 connection-error or header edge case frame",
        params={"kind": {k: k for k in EDGE_CASES}},
    )
    def edge_frame(self, kind):
        sid = self.stream_id
        if kind == "ping_bad_len":
            frame = _build_frame(FTYPE_PING, 0, 0, b"1234")
        elif kind == "settings_stream1":
            frame = _build_frame(FTYPE_SETTINGS, 0, sid, b"")
        elif kind == "winupd_zero":
            frame = _build_frame(FTYPE_WINDOW_UPDATE, 0, 0, struct.pack("!I", 0))
        elif kind == "unexpected_cont":
            frame = _build_frame(FTYPE_CONTINUATION, FLAG_END_HEADERS, sid, _encode_headers([("x-a", "1")]))
        elif kind == "unknown_frame":
            frame = _build_frame(0xFF, 0, 0, b"abcd")
        elif kind == "unknown_frame_stream":
            frame = _build_frame(0xFF, 0, sid, b"abcd")
        elif kind == "hdr_ctl_nul":
            frame = _build_frame(
                FTYPE_HEADERS,
                FLAG_END_HEADERS | FLAG_END_STREAM,
                sid,
                _encode_headers([(":status", "200"), ("x-b", "a\x00b")]),
            )
        elif kind == "hdr_ctl_cr":
            frame = _build_frame(
                FTYPE_HEADERS,
                FLAG_END_HEADERS | FLAG_END_STREAM,
                sid,
                _encode_headers([(":status", "200"), ("x-b", "a\rb")]),
            )
        elif kind == "hdr_lead_space":
            frame = _build_frame(
                FTYPE_HEADERS,
                FLAG_END_HEADERS | FLAG_END_STREAM,
                sid,
                _encode_headers([(":status", "200"), ("x-b", " val")]),
            )
        elif kind == "hdr_trail_space":
            frame = _build_frame(
                FTYPE_HEADERS,
                FLAG_END_HEADERS | FLAG_END_STREAM,
                sid,
                _encode_headers([(":status", "200"), ("x-b", "val ")]),
            )
        elif kind == "hdr_empty_name":
            frame = _build_frame(
                FTYPE_HEADERS,
                FLAG_END_HEADERS | FLAG_END_STREAM,
                sid,
                _encode_headers([(":status", "200"), ("", "val")]),
            )
        elif kind == "hdr_status_099":
            frame = _build_frame(
                FTYPE_HEADERS, FLAG_END_HEADERS | FLAG_END_STREAM, sid, _encode_headers([(":status", "099")])
            )
        elif kind == "hdr_status_600":
            frame = _build_frame(
                FTYPE_HEADERS, FLAG_END_HEADERS | FLAG_END_STREAM, sid, _encode_headers([(":status", "600")])
            )
        elif kind == "hdr_te_trailers":
            frame = _build_frame(
                FTYPE_HEADERS,
                FLAG_END_HEADERS | FLAG_END_STREAM,
                sid,
                _encode_headers([(":status", "200"), ("te", "trailers")]),
            )
        elif kind == "hdr_transfer_enc":
            frame = _build_frame(
                FTYPE_HEADERS,
                FLAG_END_HEADERS | FLAG_END_STREAM,
                sid,
                _encode_headers([(":status", "200"), ("transfer-encoding", "chunked")]),
            )
        else:
            raise ValueError(kind)
        return self._send_and_observe(frame)
