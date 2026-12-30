"""Reproduces the curl demo's findings without otchri.

Each case runs unmodified curl against local loopback servers (127.0.0.1 on ephemeral ports) and prints BUG while
curl still behaves as found, OK once it does not (BUG marks the observed behaviour; redirect_bounce_header_vs_user
is an underspecified difference between -u and -H Authorization).

Usage: python3 repro/repro.py [--curl PATH] [--case NAME]
"""

import argparse
import contextlib
import http.server
import os
import select
import shutil
import socket
import ssl
import struct
import subprocess
import tempfile
import threading
import time

CLIENT_PREFACE = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"
CURL_BIN = "curl"


def _make_ssl_ctx(tmpdir: str, alpn: list[str] | None = None) -> ssl.SSLContext:
    cert = os.path.join(tmpdir, "cert.pem")
    key = os.path.join(tmpdir, "key.pem")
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
            key,
            "-out",
            cert,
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
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=cert, keyfile=key)
    if alpn:
        ctx.set_alpn_protocols(alpn)
    return ctx


def _listen() -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", 0))
    s.listen(8)
    return s


def _read_http1(sock: socket.socket) -> dict[str, str] | None:
    sock.settimeout(3.0)
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            return None
        buf += chunk
    head, rest = buf.split(b"\r\n\r\n", 1)
    lines = head.decode("iso-8859-1").split("\r\n")
    method, target, *_ = lines[0].split(" ")
    hdrs: dict[str, str] = {"_method": method, "_target": target}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            hdrs[k.strip().lower()] = v.strip()
    cl = int(hdrs.get("content-length", "0") or "0")
    while len(rest) < cl:
        chunk = sock.recv(cl - len(rest))
        if not chunk:
            break
        rest += chunk
    hdrs["_body"] = rest.decode("iso-8859-1")
    return hdrs


def _hpack_str(s: str) -> bytes:
    b = s.encode("latin-1")
    assert len(b) < 127
    return bytes([len(b)]) + b


def _encode_headers(pairs: list[tuple[str, str]]) -> bytes:
    out = bytearray()
    for name, val in pairs:
        out.append(0x00)
        out.extend(_hpack_str(name))
        out.extend(_hpack_str(val))
    return bytes(out)


def _h2_frame(ftype: int, flags: int, sid: int, payload: bytes = b"") -> bytes:
    n = len(payload)
    return bytes([(n >> 16) & 0xFF, (n >> 8) & 0xFF, n & 0xFF]) + struct.pack("!BBI", ftype, flags, sid) + payload


def _h2_handshake(conn: socket.socket) -> bytes:
    """Completes the server side of an HTTP/2 handshake and waits for stream 1 HEADERS."""
    conn.settimeout(3.0)
    buf = b""
    while len(buf) < len(CLIENT_PREFACE):
        buf += conn.recv(4096)
    assert buf.startswith(CLIENT_PREFACE)
    buf = buf[len(CLIENT_PREFACE) :]
    conn.sendall(_h2_frame(0x4, 0, 0, b""))
    got_hdrs = False
    got_ack = False
    while not (got_hdrs and got_ack):
        while len(buf) < 9:
            buf += conn.recv(4096)
        n = (buf[0] << 16) | (buf[1] << 8) | buf[2]
        while len(buf) < 9 + n:
            buf += conn.recv(4096)
        ft, fl = buf[3], buf[4]
        buf = buf[9 + n :]
        if ft == 0x4:
            if fl & 0x1:
                got_ack = True
            else:
                conn.sendall(_h2_frame(0x4, 0x1, 0, b""))
        elif ft == 0x1:
            got_hdrs = True
    return buf


def referer_https_to_http_leak() -> bool:
    """b1: curl -L -e '...;auto' sends HTTPS Referer over plaintext HTTP on downgrade redirect (RFC 9110 §10.1.3)."""
    tmp = tempfile.mkdtemp(prefix="repro-curl-")
    srv_tls, srv_http = _listen(), _listen()
    try:
        ctx = _make_ssl_ctx(tmp)
        p_tls, p_http = srv_tls.getsockname()[1], srv_http.getsockname()[1]
        proc = subprocess.Popen(
            [
                CURL_BIN, "-sS", "-k", "-L", "--http1.1", "--no-alpn",
                "-e", "https://ref.example/init;auto",
                "--resolve", f"a.example:{p_tls}:127.0.0.1",
                "--resolve", f"a.example:{p_http}:127.0.0.1",
                f"https://a.example:{p_tls}/start",
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        c1 = ctx.wrap_socket(srv_tls.accept()[0], server_side=True)
        _read_http1(c1)
        c1.sendall(f"HTTP/1.1 302 Found\r\nLocation: http://a.example:{p_http}/r\r\nContent-Length: 0\r\n\r\n".encode())
        c2, _ = srv_http.accept()
        req2 = _read_http1(c2)
        c2.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        proc.wait(timeout=3)
        c1.close()
        c2.close()
        ref = (req2 or {}).get("referer")
        print(f"    HTTP request received Referer: {ref!r}")
        return bool(ref and ref.startswith("https://"))
    finally:
        srv_tls.close()
        srv_http.close()
        shutil.rmtree(tmp, ignore_errors=True)


def _run_anyauth_sequence(challenges: list[str]) -> list[str | None]:
    tmp = tempfile.mkdtemp(prefix="repro-curl-")
    srv = _listen()
    try:
        ctx = _make_ssl_ctx(tmp)
        port = srv.getsockname()[1]
        proc = subprocess.Popen(
            [
                CURL_BIN, "-sS", "-k", "-L", "--http1.1", "--no-alpn",
                "--anyauth", "-u", "alice:secret",
                "--resolve", f"a.example:{port}:127.0.0.1",
                f"https://a.example:{port}/start",
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        conn = ctx.wrap_socket(srv.accept()[0], server_side=True)
        schemes: list[str | None] = []
        _read_http1(conn)
        for hdr in challenges:
            conn.sendall(f"HTTP/1.1 401 Unauthorized\r\nWWW-Authenticate: {hdr}\r\nContent-Length: 0\r\n\r\n".encode())
            req = _read_http1(conn)
            if req is None:
                schemes.append(None)
                break
            auth = req.get("authorization")
            schemes.append(auth.split(" ", 1)[0] if auth else "noauth")
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            proc.wait(timeout=3)
        conn.close()
        return schemes
    finally:
        srv.close()
        shutil.rmtree(tmp, ignore_errors=True)


def anyauth_digest_to_basic_downgrade() -> bool:
    """b12: --anyauth downgrades from Digest to Basic on 401 Digest -> 401 Basic."""
    schemes = _run_anyauth_sequence(['Digest realm="r", nonce="n1", qop="auth"', 'Basic realm="r"'])
    print(f"    auth schemes sent: {schemes}")
    return schemes == ["Digest", "Basic"]


def anyauth_forgets_failed_basic() -> bool:
    """b15: --anyauth retries Basic a second time after Basic -> Digest -> Basic."""
    schemes = _run_anyauth_sequence(['Basic realm="r"', 'Digest realm="r", nonce="n1", qop="auth"', 'Basic realm="r"'])
    print(f"    auth schemes sent: {schemes}")
    return schemes == ["Basic", "Digest", "Basic"]


def anyauth_stale_infinite_loop() -> bool:
    """b23: --anyauth retries indefinitely on repeated 401 Digest stale=true with identical nonce."""
    schemes = _run_anyauth_sequence(['Digest realm="r", nonce="same", qop="auth", stale=true'] * 12)
    print(f"    retries on identical stale=true nonce: {len([s for s in schemes if s == 'Digest'])}/12")
    return len(schemes) == 12 and all(s == "Digest" for s in schemes)


def redirect_bounce_header_vs_user() -> bool:
    """b17 (underspecified): on A -> B -> A redirect, -u drops auth permanently while -H Authorization restores it."""
    tmp = tempfile.mkdtemp(prefix="repro-curl-")
    srv = _listen()
    try:
        ctx = _make_ssl_ctx(tmp)
        port = srv.getsockname()[1]
        results = {}
        auth_variants = [
            ("user", ["-u", "alice:secret"]),
            ("header", ["-H", "Authorization: Basic YWxpY2U6c2VjcmV0"]),
        ]
        for label, flag in auth_variants:
            proc = subprocess.Popen(
                [
                    CURL_BIN, "-sS", "-k", "-L", "--http1.1", "--no-alpn", *flag, "-d", "k=v",
                    "--resolve", f"a.example:{port}:127.0.0.1",
                    "--resolve", f"b.example:{port}:127.0.0.1",
                    f"https://a.example:{port}/start",
                ],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            c1 = ctx.wrap_socket(srv.accept()[0], server_side=True)
            _read_http1(c1)
            c1.sendall(
                f"HTTP/1.1 307 Temporary Redirect\r\nLocation: https://b.example:{port}/b\r\n"
                "Content-Length: 0\r\n\r\n".encode()
            )
            c2 = ctx.wrap_socket(srv.accept()[0], server_side=True)
            _read_http1(c2)
            c2.sendall(
                f"HTTP/1.1 307 Temporary Redirect\r\nLocation: https://a.example:{port}/back\r\n"
                "Content-Length: 0\r\n\r\n".encode()
            )
            req3 = _read_http1(c1)
            c1.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            proc.wait(timeout=3)
            c1.close()
            c2.close()
            results[label] = (req3 or {}).get("authorization")
        print(f"    on return to origin A: -u -> {results['user']!r}, -H -> {results['header']!r}")
        return results["user"] is None and results["header"] is not None
    finally:
        srv.close()
        shutil.rmtree(tmp, ignore_errors=True)


def _cookie_server_pair(tmpdir: str):
    class _Srv(http.server.HTTPServer):
        allow_reuse_address = True
        next_sc: str | None = None
        last_cookie: str | None = None

    class _H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.server.last_cookie = self.headers.get("Cookie")
            sc = self.server.next_sc
            self.server.next_sc = None
            self.send_response(200)
            if sc:
                self.send_header("Set-Cookie", sc)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    http_s = _Srv(("127.0.0.1", 0), _H)
    https_s = _Srv(("127.0.0.1", 0), _H)
    https_s.socket = _make_ssl_ctx(tmpdir).wrap_socket(https_s.socket, server_side=True)
    threading.Thread(target=http_s.serve_forever, daemon=True).start()
    threading.Thread(target=https_s.serve_forever, daemon=True).start()
    return http_s, https_s


def cookie_leave_secure_alone_bypass() -> bool:
    """b26/b67: HTTP injects Domain=a.example; Path=/ or host-only Path=/ alongside HTTPS Secure cookie on Path=/p."""
    tmp = tempfile.mkdtemp(prefix="repro-curl-")
    http_s, https_s = _cookie_server_pair(tmp)
    try:
        p_http, p_https = http_s.server_address[1], https_s.server_address[1]
        jar = os.path.join(tmp, "jar.txt")

        def run(scheme: str, path: str, sc: str | None = None):
            srv, port = (https_s, p_https) if scheme == "https" else (http_s, p_http)
            srv.next_sc = sc
            subprocess.run(
                [
                    CURL_BIN, "-sS", "-k", "--http1.1", "--no-alpn", "-b", jar, "-c", jar,
                    "--resolve", f"a.example:{port}:127.0.0.1", f"{scheme}://a.example:{port}{path}",
                ],
                check=True, stdout=subprocess.DEVNULL,
            )
            return srv.last_cookie

        run("https", "/p/set", "c=https_sec; Path=/p; Secure")
        run("http", "/p/set", "c=http_dom; Domain=a.example; Path=/")
        got_dom = run("https", "/p/check")

        os.remove(jar)
        run("https", "/p/set", "c=https_sec; Path=/p; Secure")
        run("http", "/p/set", "c=http_root; Path=/")
        got_root = run("https", "/p/check")

        print(f"    HTTPS /p/check after HTTP Domain+Path=/: {got_dom!r}; after HTTP Path=/: {got_root!r}")
        return got_dom == "c=https_sec; c=http_dom" and got_root == "c=https_sec; c=http_root"
    finally:
        http_s.shutdown()
        http_s.server_close()
        https_s.shutdown()
        https_s.server_close()
        shutil.rmtree(tmp, ignore_errors=True)


def cookie_max_age_invalid_persists() -> bool:
    """b76/b78: Max-Age=3600abc and Max-Age=+3600 persist cookies across -j (RFC 6265 §5.2.2)."""
    tmp = tempfile.mkdtemp(prefix="repro-curl-")
    http_s, https_s = _cookie_server_pair(tmp)
    try:
        p_http = http_s.server_address[1]
        got = {}
        cases = [
            ("trail", "c=val_trail; Path=/p; Max-Age=3600abc"),
            ("plus", "c=val_plus; Path=/p; Max-Age=+3600"),
        ]
        for label, sc in cases:
            jar = os.path.join(tmp, f"{label}.txt")
            http_s.next_sc = sc
            subprocess.run(
                [
                    CURL_BIN, "-sS", "--http1.1", "-b", jar, "-c", jar,
                    "--resolve", f"a.example:{p_http}:127.0.0.1", f"http://a.example:{p_http}/p/set",
                ],
                check=True, stdout=subprocess.DEVNULL,
            )
            subprocess.run(
                [
                    CURL_BIN, "-sS", "--http1.1", "-j", "-b", jar, "-c", jar,
                    "--resolve", f"a.example:{p_http}:127.0.0.1", f"http://a.example:{p_http}/p/check",
                ],
                check=True, stdout=subprocess.DEVNULL,
            )
            got[label] = http_s.last_cookie
        print(f"    survived -j: Max-Age=3600abc -> {got['trail']!r}, Max-Age=+3600 -> {got['plus']!r}")
        return got["trail"] == "c=val_trail" and got["plus"] == "c=val_plus"
    finally:
        http_s.shutdown()
        http_s.server_close()
        https_s.shutdown()
        https_s.server_close()
        shutil.rmtree(tmp, ignore_errors=True)


def _hsts_test(sts_header: str, check_url: str) -> str:
    tmp = tempfile.mkdtemp(prefix="repro-curl-")
    class _Srv(http.server.HTTPServer):
        allow_reuse_address = True
        next_sts: str | None = None
        hit: str | None = None

    def make_handler(scheme: str):
        class _H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.server.hit = scheme
                sts = self.server.next_sts
                self.server.next_sts = None
                self.send_response(200)
                if sts:
                    self.send_header("Strict-Transport-Security", sts)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")
        return _H

    http_s = _Srv(("127.0.0.1", 0), make_handler("http"))
    https_s = _Srv(("127.0.0.1", 0), make_handler("https"))
    https_s.socket = _make_ssl_ctx(tmp).wrap_socket(https_s.socket, server_side=True)
    threading.Thread(target=http_s.serve_forever, daemon=True).start()
    threading.Thread(target=https_s.serve_forever, daemon=True).start()
    try:
        p_http, p_https = http_s.server_address[1], https_s.server_address[1]
        hsts = os.path.join(tmp, "hsts.txt")
        common = [
            CURL_BIN, "-sS", "-k", "--http1.1", "--no-alpn", "--hsts", hsts,
            "--connect-to", f"a.example:80:127.0.0.1:{p_http}",
            "--connect-to", f"a.example:443:127.0.0.1:{p_https}",
            "--connect-to", f"sub.a.example:80:127.0.0.1:{p_http}",
            "--connect-to", f"sub.a.example:443:127.0.0.1:{p_https}",
        ]
        https_s.next_sts = sts_header
        subprocess.run(common + ["https://a.example/"], check=True, stdout=subprocess.DEVNULL)
        http_s.hit = https_s.hit = None
        subprocess.run(common + [check_url], check=True, stdout=subprocess.DEVNULL)
        return https_s.hit or http_s.hit or "none"
    finally:
        http_s.shutdown()
        http_s.server_close()
        https_s.shutdown()
        https_s.server_close()
        shutil.rmtree(tmp, ignore_errors=True)


def hsts_include_subdomains_value() -> bool:
    """b81/b96: includeSubDomains=false activates includeSubDomains (RFC 6797 §6.1.2)."""
    scheme = _hsts_test("max-age=3600; includeSubDomains=false", "http://sub.a.example/")
    print(f"    http://sub.a.example/ after 'includeSubDomains=false' -> {scheme}")
    return scheme == "https"


def hsts_quoted_semicolon_in_unknown() -> bool:
    """b90: unknown=\"a; includeSubDomains\" activates includeSubDomains (RFC 6797 §6.1)."""
    scheme = _hsts_test('max-age=3600; unknown="a; includeSubDomains"', "http://sub.a.example/")
    print(f"    http://sub.a.example/ after unknown quoted-string -> {scheme}")
    return scheme == "https"


def hsts_max_age_leading_plus() -> bool:
    """b93: max-age=+3600 activates HSTS (RFC 6797 §6.1.1)."""
    scheme = _hsts_test("max-age=+3600", "http://a.example/")
    print(f"    http://a.example/ after 'max-age=+3600' -> {scheme}")
    return scheme == "https"


def hsts_max_age_trailing_chars() -> bool:
    """b94: max-age=3600abc activates HSTS (RFC 6797 §6.1.1)."""
    scheme = _hsts_test("max-age=3600abc", "http://a.example/")
    print(f"    http://a.example/ after 'max-age=3600abc' -> {scheme}")
    return scheme == "https"


def hsts_comma_separated() -> bool:
    """b95: 'max-age=3600, max-age=0' activates HSTS (RFC 6797 §6.1)."""
    scheme = _hsts_test("max-age=3600, max-age=0", "http://a.example/")
    print(f"    http://a.example/ after 'max-age=3600, max-age=0' -> {scheme}")
    return scheme == "https"


def h2_hang_after_goaway() -> bool:
    """b97: HTTP/2 sends GOAWAY(PROTOCOL_ERROR) on DATA before HEADERS and hangs without closing TCP."""
    srv = _listen()
    try:
        port = srv.getsockname()[1]
        proc = subprocess.Popen(
            [CURL_BIN, "-sS", "--http2-prior-knowledge", f"http://127.0.0.1:{port}/a"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        conn, _ = srv.accept()
        _h2_handshake(conn)
        conn.sendall(_h2_frame(0x0, 0, 1, b"hi"))  # DATA before HEADERS
        conn.settimeout(0.5)
        raw = conn.recv(4096)
        got_goaway = len(raw) >= 17 and raw[3] == 0x7 and struct.unpack("!I", raw[13:17])[0] == 0x1
        # Wait 0.4s to verify curl neither closes TCP nor exits
        r, _, _ = select.select([conn], [], [], 0.4)
        closed = False
        if r:
            closed = conn.recv(4096) == b""
        still_running = proc.poll() is None
        print(
            f"    sent GOAWAY(PROTOCOL_ERROR)={got_goaway}, "
            f"closed_tcp={closed}, still_running_after_400ms={still_running}"
        )
        proc.kill()
        proc.wait()
        conn.close()
        return got_goaway and not closed and still_running
    finally:
        srv.close()


def h2_post_retried_after_200_http11_req() -> bool:
    """b104: POST over h2 receiving 200 HEADERS then HTTP_1_1_REQUIRED retries POST over HTTP/1.1 (RFC 9113 §8.7)."""
    tmp = tempfile.mkdtemp(prefix="repro-curl-")
    srv = _listen()
    try:
        ctx = _make_ssl_ctx(tmp, alpn=["h2", "http/1.1"])
        port = srv.getsockname()[1]
        proc = subprocess.Popen(
            [CURL_BIN, "-sS", "-k", "--http2", "-d", "k=v", "--resolve", f"a.example:{port}:127.0.0.1", f"https://a.example:{port}/a"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        c1 = ctx.wrap_socket(srv.accept()[0], server_side=True)
        _h2_handshake(c1)
        c1.sendall(_h2_frame(0x1, 0x4, 1, _encode_headers([(":status", "200")])))
        time.sleep(0.02)
        c1.sendall(_h2_frame(0x3, 0, 1, struct.pack("!I", 0xD)))  # RST_STREAM(HTTP_1_1_REQUIRED)
        srv.settimeout(0.5)
        try:
            raw_c2, _ = srv.accept()
        except TimeoutError:
            c1.close()
            proc.wait(timeout=3)
            print(f"    no retry connection opened; rc={proc.returncode}")
            return False
        c2 = ctx.wrap_socket(raw_c2, server_side=True)
        alpn2 = c2.selected_alpn_protocol()
        req2 = _read_http1(c2)
        c2.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\nConnection: close\r\n\r\nh1ok")
        out, _ = proc.communicate(timeout=3)
        c1.close()
        c2.close()
        method2 = (req2 or {}).get("_method")
        body2 = (req2 or {}).get("_body")
        print(f"    2nd connection ALPN={alpn2!r}, method={method2!r}, body={body2!r}, rc={proc.returncode}")
        return alpn2 == "http/1.1" and method2 == "POST" and body2 == "k=v" and proc.returncode == 0
    finally:
        srv.close()
        shutil.rmtree(tmp, ignore_errors=True)


def h2c_upgrade_ignores_protocol() -> bool:
    """b111: curl --http2 blindly switches to h2c on 101 Switching Protocols with Upgrade: foo (RFC 9110 §15.2.2)."""
    srv = _listen()
    try:
        port = srv.getsockname()[1]
        proc = subprocess.Popen(
            [CURL_BIN, "-sS", "--http2", f"http://127.0.0.1:{port}/start"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        conn, _ = srv.accept()
        _read_http1(conn)
        conn.sendall(
            b"HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: foo\r\n\r\n"
            + _h2_frame(0x4, 0, 0, b"")
        )
        conn.settimeout(0.5)
        try:
            data = conn.recv(4096)
        except (TimeoutError, OSError):
            data = b""
        sent_preface = data.startswith(CLIENT_PREFACE)
        if sent_preface:
            with contextlib.suppress(OSError):
                conn.sendall(
                    _h2_frame(0x4, 0x1, 0, b"") + _h2_frame(0x1, 0x5, 1, _encode_headers([(":status", "200")]))
                )
        try:
            proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        conn.close()
        print(f"    sent HTTP/2 preface on 'Upgrade: foo'={sent_preface}, exit_code={proc.returncode}")
        return sent_preface and proc.returncode == 0
    finally:
        srv.close()


def _h2_header_exit_codes(cases: list[tuple[str, list[tuple[str, str]]]]) -> dict[str, int]:
    srv = _listen()
    try:
        port = srv.getsockname()[1]
        rcs: dict[str, int] = {}
        for label, pairs in cases:
            proc = subprocess.Popen(
                [CURL_BIN, "-sS", "--http2-prior-knowledge", f"http://127.0.0.1:{port}/a"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            conn, _ = srv.accept()
            _h2_handshake(conn)
            conn.sendall(_h2_frame(0x1, 0x5, 1, _encode_headers(pairs)))
            proc.wait(timeout=3)
            conn.close()
            rcs[label] = proc.returncode
        return rcs
    finally:
        srv.close()


def h2_header_whitespace() -> bool:
    """b112a: HTTP/2 accepts leading/trailing ASCII whitespace in response header values (RFC 9113 §8.2.1)."""
    rcs = _h2_header_exit_codes([
        ("lead_space", [(":status", "200"), ("x-b", " val")]),
        ("trail_space", [(":status", "200"), ("x-b", "val ")]),
    ])
    print(f"    exit codes (expected non-zero): {rcs}")
    return any(rc == 0 for rc in rcs.values())


def h2_response_te_trailers() -> bool:
    """b112b: HTTP/2 accepts connection-specific 'te: trailers' in responses (RFC 9113 §8.2.2)."""
    rcs = _h2_header_exit_codes([("te_trailers", [(":status", "200"), ("te", "trailers")])])
    print(f"    exit codes (expected non-zero): {rcs}")
    return rcs["te_trailers"] == 0


CASES = {
    "referer_https_to_http_leak": referer_https_to_http_leak,
    "anyauth_digest_to_basic_downgrade": anyauth_digest_to_basic_downgrade,
    "anyauth_forgets_failed_basic": anyauth_forgets_failed_basic,
    "anyauth_stale_infinite_loop": anyauth_stale_infinite_loop,
    "redirect_bounce_header_vs_user": redirect_bounce_header_vs_user,
    "cookie_leave_secure_alone_bypass": cookie_leave_secure_alone_bypass,
    "cookie_max_age_invalid_persists": cookie_max_age_invalid_persists,
    "hsts_include_subdomains_value": hsts_include_subdomains_value,
    "hsts_quoted_semicolon_in_unknown": hsts_quoted_semicolon_in_unknown,
    "hsts_max_age_leading_plus": hsts_max_age_leading_plus,
    "hsts_max_age_trailing_chars": hsts_max_age_trailing_chars,
    "hsts_comma_separated": hsts_comma_separated,
    "h2_hang_after_goaway": h2_hang_after_goaway,
    "h2_post_retried_after_200_http11_req": h2_post_retried_after_200_http11_req,
    "h2c_upgrade_ignores_protocol": h2c_upgrade_ignores_protocol,
    "h2_header_whitespace": h2_header_whitespace,
    "h2_response_te_trailers": h2_response_te_trailers,
}


def main():
    global CURL_BIN
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--curl", default="curl", help="path to curl binary")
    parser.add_argument("--case", choices=sorted(CASES))
    args = parser.parse_args()
    CURL_BIN = args.curl
    ver_out = subprocess.check_output([CURL_BIN, "--version"], text=True)
    print(ver_out.splitlines()[0])
    has_h2 = "HTTP2" in ver_out
    for name, case in CASES.items():
        if args.case and name != args.case:
            continue
        print(name)
        if name.startswith("h2") and not has_h2:
            print("  SKIP (curl built without HTTP2)")
            continue
        print("  BUG" if case() else "  OK")


if __name__ == "__main__":
    main()
