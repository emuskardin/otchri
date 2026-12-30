import select
import socket
import struct
import subprocess
import time

from otchri.input_mapper import InputMapper, action


CLIENT_PREFACE = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"

FTYPE_DATA = 0x0
FTYPE_HEADERS = 0x1
FTYPE_PRIORITY = 0x2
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
    """Encode header list using RFC 7541 §6.2.2 literal without indexing (new name)."""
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
    elif ftype == FTYPE_PING:
        info["ack"] = bool(flags & FLAG_ACK)
        info["opaque"] = payload.decode("latin-1", errors="replace")
    elif ftype == FTYPE_SETTINGS:
        info["ack"] = bool(flags & FLAG_ACK)
    return info


BAD_HEADERS = {
    "connection": [(":status", "200"), ("connection", "keep-alive")],
    "te_gzip": [(":status", "200"), ("te", "gzip")],
    "upper_name": [(":status", "200"), ("X-Upper", "1")],
    "status_101": [(":status", "101")],
    "missing_status": [("content-type", "text/plain")],
    "dup_status": [(":status", "200"), (":status", "200")],
    "req_pseudo": [(":status", "200"), (":method", "GET")],
    "pseudo_after": [("x-foo", "bar"), (":status", "200")],
    "cl_mismatch": [(":status", "200"), ("content-length", "10")],
    "status_text": [(":status", "200 OK")],
    "host_hdr": [(":status", "200"), ("host", "127.0.0.1")],
}


class CurlH2StreamInputMapper(InputMapper):
    """Drives curl --http2-prior-knowledge as an interactive HTTP/2 client."""

    def setup(self):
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

    def _accept_h2_conn(self, timeout=4.0):
        """Accept a new TCP connection from curl and complete HTTP/2 handshake + initial HEADERS."""
        deadline = time.monotonic() + timeout
        self.srv.settimeout(timeout)
        conn, _ = self.srv.accept()
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.conn = conn
        self.buf = b""
        self.conn_count += 1

        # Read 24-byte client preface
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
            raise RuntimeError(f"Invalid HTTP/2 preface: {self.buf[:24]!r}")
        self.buf = self.buf[len(CLIENT_PREFACE):]

        # Send empty server SETTINGS
        conn.sendall(_build_frame(FTYPE_SETTINGS, 0, 0, b""))

        got_headers = False
        got_settings_ack = False
        req_stream = 1
        while not (got_headers and got_settings_ack):
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            frames, eof = self._read_available_frames(timeout=min(0.2, rem))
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
        return got_headers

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

    def _read_available_frames(self, timeout=0.02):
        """Read bytes from self.conn if readable within timeout, returning (frames, eof)."""
        frames = self._pop_frames()
        if frames:
            return frames, False
        if self.conn is None:
            return [], True
        rlist, _, _ = select.select([self.conn], [], [], timeout)
        if not rlist:
            return [], False
        try:
            chunk = self.conn.recv(8192)
        except (ConnectionResetError, BrokenPipeError, OSError):
            return [], True
        if not chunk:
            return [], True
        self.buf += chunk
        return self._pop_frames(), False

    def reset(self):
        self._cleanup()
        self.done = False
        self.exit_obs = None
        self.conn_count = 0
        self.ping_seq = 0

        extra_args = list(self.config.get("extra_args", []))
        cmd = [
            "curl",
            "-sS",
            "--http2-prior-knowledge",
            *extra_args,
            f"http://127.0.0.1:{self.port}/a",
        ]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        ok = self._accept_h2_conn(timeout=4.0)
        if not ok:
            raise RuntimeError("curl did not send initial HTTP/2 HEADERS")

    def _finish_exit(self, seen_frames):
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
            "frames": seen_frames,
            "conns": self.conn_count,
        }
        self.done = True
        self.exit_obs = obs
        return obs

    def _send_and_observe(self, raw_bytes):
        if self.done:
            return {"event": "done", "exit_code": self.exit_obs["exit_code"]}

        try:
            self.conn.sendall(raw_bytes)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return self._finish_exit([])

        seen = []
        # Phase 1: short drain (10ms) to catch immediate exit, error frames, or reconnect
        phase1_end = time.monotonic() + 0.015
        eof = False
        reconnected = False
        while time.monotonic() < phase1_end:
            watch = [self.srv] + ([self.conn] if self.conn else [])
            rlist, _, _ = select.select(watch, [], [], 0.005)
            if self.srv in rlist:
                # curl opened a new connection (e.g. retry after GOAWAY/REFUSED_STREAM)
                try:
                    self.conn.close()
                except OSError:
                    pass
                self.conn = None
                self._accept_h2_conn(timeout=2.0)
                reconnected = True
                break
            if self.conn in rlist:
                frames, is_eof = self._read_available_frames(timeout=0.0)
                for ftype, flags, sid, payload in frames:
                    seen.append(_parse_frame_summary(ftype, flags, sid, payload))
                if is_eof:
                    eof = True
                    break
            if self.proc.poll() is not None:
                eof = True
                break

        if reconnected:
            return {
                "event": "reconnected",
                "frames": seen,
                "conns": self.conn_count,
                "stream_id": self.stream_id,
            }

        if eof or self.proc.poll() is not None:
            # Wait briefly in case curl is opening a replacement connection before exiting
            rlist, _, _ = select.select([self.srv], [], [], 0.015)
            if self.srv in rlist:
                if self.conn:
                    try:
                        self.conn.close()
                    except OSError:
                        pass
                    self.conn = None
                self._accept_h2_conn(timeout=2.0)
                return {
                    "event": "reconnected",
                    "frames": seen,
                    "conns": self.conn_count,
                    "stream_id": self.stream_id,
                }
            return self._finish_exit(seen)

        # Phase 2: PING barrier to confirm curl processed the frame and is still alive
        self.ping_seq += 1
        opaque = f"P{self.ping_seq:07d}".encode("ascii")
        try:
            self.conn.sendall(_build_frame(FTYPE_PING, 0, 0, opaque))
        except (BrokenPipeError, ConnectionResetError, OSError):
            return self._finish_exit(seen)

        deadline = time.monotonic() + 0.15
        while time.monotonic() < deadline:
            watch = [self.srv] + ([self.conn] if self.conn else [])
            rlist, _, _ = select.select(watch, [], [], 0.01)
            if self.srv in rlist:
                try:
                    self.conn.close()
                except OSError:
                    pass
                self.conn = None
                self._accept_h2_conn(timeout=2.0)
                return {
                    "event": "reconnected",
                    "frames": seen,
                    "conns": self.conn_count,
                    "stream_id": self.stream_id,
                }
            if self.conn in rlist:
                frames, is_eof = self._read_available_frames(timeout=0.0)
                for ftype, flags, sid, payload in frames:
                    if ftype == FTYPE_PING and (flags & FLAG_ACK) and payload == opaque:
                        return {
                            "event": "alive",
                            "frames": seen,
                            "conns": self.conn_count,
                        }
                    seen.append(_parse_frame_summary(ftype, flags, sid, payload))
                if is_eof:
                    return self._finish_exit(seen)
            if self.proc.poll() is not None:
                return self._finish_exit(seen)

        self.done = True
        self.exit_obs = {"exit_code": None}
        return {"event": "hung", "frames": seen, "conns": self.conn_count}

    @action(doc="Send 100 Continue HEADERS (no END_STREAM)")
    def hdr_100(self):
        payload = _encode_headers([(":status", "100")])
        return self._send_and_observe(_build_frame(FTYPE_HEADERS, FLAG_END_HEADERS, self.stream_id, payload))

    @action(doc="Send 103 Early Hints HEADERS (no END_STREAM)")
    def hdr_103(self):
        payload = _encode_headers([(":status", "103"), ("link", "</x>; rel=preload")])
        return self._send_and_observe(_build_frame(FTYPE_HEADERS, FLAG_END_HEADERS, self.stream_id, payload))

    @action(doc="Send 200 OK HEADERS (no END_STREAM)")
    def hdr_200(self):
        payload = _encode_headers([(":status", "200")])
        return self._send_and_observe(_build_frame(FTYPE_HEADERS, FLAG_END_HEADERS, self.stream_id, payload))

    @action(doc="Send 204 No Content HEADERS (no END_STREAM)")
    def hdr_204(self):
        payload = _encode_headers([(":status", "204")])
        return self._send_and_observe(_build_frame(FTYPE_HEADERS, FLAG_END_HEADERS, self.stream_id, payload))

    @action(doc="Send DATA chunk 'hi' (no END_STREAM)")
    def data_chunk(self):
        return self._send_and_observe(_build_frame(FTYPE_DATA, 0, self.stream_id, b"hi"))

    @action(doc="Send final DATA '!' with END_STREAM")
    def data_end(self):
        return self._send_and_observe(_build_frame(FTYPE_DATA, FLAG_END_STREAM, self.stream_id, b"!"))

    @action(doc="Send trailers HEADERS with END_STREAM")
    def trailers_end(self):
        payload = _encode_headers([("x-tr", "1")])
        return self._send_and_observe(
            _build_frame(FTYPE_HEADERS, FLAG_END_HEADERS | FLAG_END_STREAM, self.stream_id, payload)
        )

    @action(doc="Send trailers HEADERS WITHOUT END_STREAM (RFC 9113 §8.1 violation)")
    def trailers_open(self):
        payload = _encode_headers([("x-tr", "1")])
        return self._send_and_observe(_build_frame(FTYPE_HEADERS, FLAG_END_HEADERS, self.stream_id, payload))

    @action(doc="Send PUSH_PROMISE on stream (violates client SETTINGS_ENABLE_PUSH=0)")
    def push_promise(self):
        hdrs = _encode_headers(
            [(":method", "GET"), (":scheme", "http"), (":authority", "127.0.0.1"), (":path", "/p")]
        )
        payload = struct.pack("!I", 2) + hdrs
        return self._send_and_observe(_build_frame(FTYPE_PUSH_PROMISE, FLAG_END_HEADERS, self.stream_id, payload))

    @action(doc="Send RST_STREAM(REFUSED_STREAM)")
    def rst_refused(self):
        payload = struct.pack("!I", 0x7)
        return self._send_and_observe(_build_frame(FTYPE_RST_STREAM, 0, self.stream_id, payload))

    @action(doc="Send GOAWAY(last_stream_id=0, NO_ERROR)")
    def goaway_zero(self):
        payload = struct.pack("!II", 0, 0x0)
        return self._send_and_observe(_build_frame(FTYPE_GOAWAY, 0, 0, payload))

    @action(
        doc="Send malformed HEADERS with END_STREAM",
        params={"kind": {k: k for k in BAD_HEADERS}},
    )
    def bad_hdr(self, kind):
        pairs = BAD_HEADERS[kind]
        payload = _encode_headers(pairs)
        return self._send_and_observe(
            _build_frame(FTYPE_HEADERS, FLAG_END_HEADERS | FLAG_END_STREAM, self.stream_id, payload)
        )
