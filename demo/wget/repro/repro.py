"""Reproduces the wget campaign's findings without otchri.

Each case runs unmodified wget against local loopback servers (127.0.0.1 / 127.0.0.2 on ephemeral ports) and prints
BUG while wget still behaves as found, OK once it does not (BUG marks the observed behaviour;
cookie_http_overwrites_secure is an RFC 6265 vs RFC 6265bis underspecified behaviour).

Usage: python3 repro/repro.py [--wget PATH] [--case NAME]
"""

import argparse
import os
import select
import socket
import ssl
import subprocess
import tempfile
import threading
import time

WGET_BIN = "wget"


def _set_safe_umask() -> None:
    os.umask(0o022)


def _listen(ip: str = "127.0.0.1") -> tuple[socket.socket, int]:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((ip, 0))
    s.listen(8)
    return s, s.getsockname()[1]


def _make_ssl_ctx(tmpdir: str) -> tuple[ssl.SSLContext, str]:
    cert = os.path.join(tmpdir, "cert.pem")
    key = os.path.join(tmpdir, "key.pem")
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-keyout",
            key,
            "-out",
            cert,
            "-days",
            "1",
            "-nodes",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost,IP:127.0.0.1,IP:127.0.0.2",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=cert, keyfile=key)
    return ctx, cert


def _read_http1(conn: socket.socket) -> dict[str, str] | None:
    conn.settimeout(3.0)
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = conn.recv(4096)
        if not chunk:
            return None
        buf += chunk
    head, rest = buf.split(b"\r\n\r\n", 1)
    lines = head.decode("latin-1").split("\r\n")
    parts = lines[0].split(" ")
    hdrs: dict[str, str] = {
        "_method": parts[0] if len(parts) > 0 else "",
        "_path": parts[1] if len(parts) > 1 else "",
    }
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            hdrs[k.strip().lower()] = v.strip()
    cl = int(hdrs.get("content-length", "0") or "0")
    while len(rest) < cl:
        chunk = conn.recv(cl - len(rest))
        if not chunk:
            break
        rest += chunk
    hdrs["_body"] = rest.decode("latin-1")
    return hdrs


def _base_cmd(out_path: str) -> list[str]:
    return [
        WGET_BIN,
        "--no-config",
        "--no-hsts",
        "--no-proxy",
        "--no-netrc",
        "-q",
        "-O",
        out_path,
        "--tries=1",
        "--timeout=2",
    ]


# --- Redirects, authentication, and HTTPS downgrade ---


def basic_auth_hostname_only_scope_leak() -> bool:
    """b160/b97/b101: Basic auth cache keys only on hostname, leaking across HTTPS->HTTP, port, and path."""
    # Case A: HTTPS -> HTTP downgrade
    with tempfile.TemporaryDirectory() as d:
        ctx, cert = _make_ssl_ctx(d)
        stls, ptls = _listen("127.0.0.1")
        spln, ppln = _listen("127.0.0.1")
        seen_plain: list[dict[str, str]] = []

        def srv_a():
            c1, _ = stls.accept()
            c1 = ctx.wrap_socket(c1, server_side=True)
            _read_http1(c1)
            c1.sendall(
                b'HTTP/1.1 401 Unauthorized\r\nWWW-Authenticate: Basic realm="tls"\r\n'
                b"Content-Length: 0\r\nConnection: close\r\n\r\n"
            )
            c1.close()
            c2, _ = stls.accept()
            c2 = ctx.wrap_socket(c2, server_side=True)
            _read_http1(c2)
            c2.sendall(
                f"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:{ppln}/next\r\n"
                f"Content-Length: 0\r\nConnection: close\r\n\r\n".encode()
            )
            c2.close()
            c3, _ = spln.accept()
            req = _read_http1(c3)
            if req:
                seen_plain.append(req)
            c3.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            c3.close()

        t = threading.Thread(target=srv_a, daemon=True)
        t.start()
        subprocess.run(
            _base_cmd(os.path.join(d, "o"))
            + [
                f"--ca-certificate={cert}",
                "--http-user=alice",
                "--http-password=secret",
                f"https://127.0.0.1:{ptls}/start",
            ],
            timeout=5,
        )
        t.join(timeout=3)
        stls.close()
        spln.close()
    auth_scheme = seen_plain[0].get("authorization") if seen_plain else None

    # Case B: cross-port on same host
    sa, pa = _listen("127.0.0.1")
    sb, pb = _listen("127.0.0.1")
    seen_b: list[dict[str, str]] = []

    def srv_b():
        c1, _ = sa.accept()
        _read_http1(c1)
        c1.sendall(
            b'HTTP/1.1 401 Unauthorized\r\nWWW-Authenticate: Basic realm="r"\r\n'
            b"Content-Length: 0\r\nConnection: close\r\n\r\n"
        )
        c1.close()
        c2, _ = sa.accept()
        _read_http1(c2)
        c2.sendall(
            f"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:{pb}/other\r\n"
            f"Content-Length: 0\r\nConnection: close\r\n\r\n".encode()
        )
        c2.close()
        c3, _ = sb.accept()
        req = _read_http1(c3)
        if req:
            seen_b.append(req)
        c3.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        c3.close()

    t = threading.Thread(target=srv_b, daemon=True)
    t.start()
    with tempfile.TemporaryDirectory() as d:
        subprocess.run(
            _base_cmd(os.path.join(d, "o"))
            + ["--http-user=alice", "--http-password=secret", f"http://127.0.0.1:{pa}/private/start"],
            timeout=5,
        )
    t.join(timeout=3)
    sa.close()
    sb.close()
    auth_port = seen_b[0].get("authorization") if seen_b else None

    # Case C: cross-path /private/ -> /public/
    s, p = _listen("127.0.0.1")
    seen_pub: list[dict[str, str]] = []

    def srv_c():
        c1, _ = s.accept()
        _read_http1(c1)
        c1.sendall(
            b'HTTP/1.1 401 Unauthorized\r\nWWW-Authenticate: Basic realm="r"\r\n'
            b"Content-Length: 0\r\nConnection: close\r\n\r\n"
        )
        c1.close()
        c2, _ = s.accept()
        _read_http1(c2)
        c2.sendall(
            f"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:{p}/public/page\r\n"
            f"Content-Length: 0\r\nConnection: close\r\n\r\n".encode()
        )
        c2.close()
        c3, _ = s.accept()
        req = _read_http1(c3)
        if req:
            seen_pub.append(req)
        c3.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        c3.close()

    t = threading.Thread(target=srv_c, daemon=True)
    t.start()
    with tempfile.TemporaryDirectory() as d:
        subprocess.run(
            _base_cmd(os.path.join(d, "o"))
            + ["--http-user=alice", "--http-password=secret", f"http://127.0.0.1:{p}/private/start"],
            timeout=5,
        )
    t.join(timeout=3)
    s.close()
    auth_path = seen_pub[0].get("authorization") if seen_pub else None

    print(f"    HTTPS->HTTP: {auth_scheme!r}, cross-port: {auth_port!r}, cross-path: {auth_path!r}")
    return any(x and x.startswith("Basic ") for x in (auth_scheme, auth_port, auth_path))


def auth_no_challenge_cross_host_leak() -> bool:
    """b109: --auth-no-challenge leaks Authorization: Basic across hosts (127.0.0.1 -> 127.0.0.2)."""
    sa, pa = _listen("127.0.0.1")
    sb, pb = _listen("127.0.0.2")
    seen_b: list[dict[str, str]] = []

    def srv():
        c1, _ = sa.accept()
        _read_http1(c1)
        c1.sendall(
            f"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.2:{pb}/other\r\n"
            f"Content-Length: 0\r\nConnection: close\r\n\r\n".encode()
        )
        c1.close()
        c2, _ = sb.accept()
        req = _read_http1(c2)
        if req:
            seen_b.append(req)
        c2.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        c2.close()

    t = threading.Thread(target=srv, daemon=True)
    t.start()
    with tempfile.TemporaryDirectory() as d:
        subprocess.run(
            _base_cmd(os.path.join(d, "o"))
            + [
                "--auth-no-challenge",
                "--http-user=alice",
                "--http-password=secret",
                f"http://127.0.0.1:{pa}/private/start",
            ],
            timeout=5,
        )
    t.join(timeout=3)
    sa.close()
    sb.close()
    auth = seen_b[0].get("authorization") if seen_b else None
    print(f"    127.0.0.2 Authorization: {auth!r}")
    return bool(auth and auth.startswith("Basic "))


def basic_auth_persists_after_digest() -> bool:
    """b55: After Host A rejects Basic with 401 Digest, next redirect to Host A still sends Basic."""
    s, p = _listen("127.0.0.1")
    auths: list[str | None] = []

    def srv():
        responses = [
            (
                'HTTP/1.1 401 Unauthorized\r\nWWW-Authenticate: Basic realm="r"\r\n'
                "Content-Length: 0\r\nConnection: close\r\n\r\n"
            ),
            (
                f"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:{p}/n1\r\n"
                "Content-Length: 0\r\nConnection: close\r\n\r\n"
            ),
            (
                'HTTP/1.1 401 Unauthorized\r\n'
                'WWW-Authenticate: Digest realm="r", nonce="deadbeef", qop="auth", algorithm=MD5\r\n'
                "Content-Length: 0\r\nConnection: close\r\n\r\n"
            ),
            (
                f"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:{p}/n2\r\n"
                "Content-Length: 0\r\nConnection: close\r\n\r\n"
            ),
            "HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok",
        ]
        for resp in responses:
            c, _ = s.accept()
            req = _read_http1(c)
            auths.append((req.get("authorization") or "").split(" ")[0] or None if req else None)
            c.sendall(resp.encode("latin-1"))
            c.close()

    t = threading.Thread(target=srv, daemon=True)
    t.start()
    with tempfile.TemporaryDirectory() as d:
        subprocess.run(
            _base_cmd(os.path.join(d, "o"))
            + ["--http-user=alice", "--http-password=secret", f"http://127.0.0.1:{p}/start"],
            timeout=5,
        )
    t.join(timeout=3)
    s.close()
    print(f"    Authorization schemes per request: {auths}")
    return len(auths) == 5 and auths[3] == "Digest" and auths[4] == "Basic"


def https_to_http_referer_leak() -> bool:
    """b166: HTTPS -> HTTP 302 downgrade leaks HTTPS Referer header in plaintext (RFC 9110 §10.1.3)."""
    with tempfile.TemporaryDirectory() as d:
        ctx, cert = _make_ssl_ctx(d)
        stls, ptls = _listen("127.0.0.1")
        spln, ppln = _listen("127.0.0.1")
        seen_plain: list[dict[str, str]] = []

        def srv():
            c1, _ = stls.accept()
            c1 = ctx.wrap_socket(c1, server_side=True)
            _read_http1(c1)
            c1.sendall(
                f"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:{ppln}/next\r\n"
                f"Content-Length: 0\r\nConnection: close\r\n\r\n".encode()
            )
            c1.close()
            c2, _ = spln.accept()
            req = _read_http1(c2)
            if req:
                seen_plain.append(req)
            c2.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            c2.close()

        t = threading.Thread(target=srv, daemon=True)
        t.start()
        subprocess.run(
            _base_cmd(os.path.join(d, "o"))
            + [
                f"--ca-certificate={cert}",
                "--referer=https://secret.example/ref",
                f"https://127.0.0.1:{ptls}/start",
            ],
            timeout=5,
        )
        t.join(timeout=3)
        stls.close()
        spln.close()
    ref = seen_plain[0].get("referer") if seen_plain else None
    print(f"    plain HTTP Referer: {ref!r}")
    return ref == "https://secret.example/ref"


# --- Resume (-c) and timestamping (-N) ---


def _run_file_step(d: str, flags: list[str], resp_bytes: bytes) -> tuple[int, bytes]:
    s, p = _listen("127.0.0.1")

    def srv():
        c, _ = s.accept()
        _read_http1(c)
        c.sendall(resp_bytes)
        c.close()

    t = threading.Thread(target=srv, daemon=True)
    t.start()
    proc = subprocess.run(
        [
            WGET_BIN,
            "--no-config",
            "--no-hsts",
            "--no-proxy",
            "--no-netrc",
            "-q",
            "--tries=1",
            "--timeout=2",
            "-P",
            d,
        ]
        + flags
        + [f"http://127.0.0.1:{p}/file.txt"],
        timeout=5,
    )
    t.join(timeout=3)
    s.close()
    fp = os.path.join(d, "file.txt")
    return proc.returncode, open(fp, "rb").read() if os.path.exists(fp) else b""


def resume_200_corrupts_file() -> bool:
    """b127: wget -c on a 5-byte file receiving 200 OK (10 bytes) fails to overwrite with full body."""
    with tempfile.TemporaryDirectory() as d:
        with open(os.path.join(d, "file.txt"), "wb") as f:
            f.write(b"AAAAA")
        rc, body = _run_file_step(
            d,
            ["-c"],
            b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\nLast-Modified: Tue, 02 Jan 2024 00:00:00 GMT\r\n"
            b"Connection: close\r\n\r\nBBBBB22222",
        )
    print(f"    rc={rc}, file={body!r} (expected b'BBBBB22222')")
    return rc == 0 and body != b"BBBBB22222"


def timestamping_truncated_304_exit0() -> bool:
    """b128: Truncated wget -N leaves file with fresh mtime; retry wget -N gets 304 and exits 0 with truncated file."""
    with tempfile.TemporaryDirectory() as d:
        rc1, body1 = _run_file_step(
            d,
            ["-N"],
            b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\nLast-Modified: Mon, 01 Jan 2024 00:00:00 GMT\r\n"
            b"Connection: close\r\n\r\nAAAAA",
        )
        rc2, body2 = _run_file_step(
            d,
            ["-N"],
            b"HTTP/1.1 304 Not Modified\r\nLast-Modified: Mon, 01 Jan 2024 00:00:00 GMT\r\nConnection: close\r\n\r\n",
        )
    print(f"    step1=(rc={rc1}, {body1!r}), step2=(rc={rc2}, {body2!r})")
    return rc1 != 0 and rc2 == 0 and body2 == b"AAAAA"


def resume_timestamping_ims_304_exit0() -> bool:
    """b126: wget -c -N sends If-Modified-Since + Range; RFC 9110 server replies 304 and wget exits 0 truncated."""
    with tempfile.TemporaryDirectory() as d:
        fp = os.path.join(d, "file.txt")
        with open(fp, "wb") as f:
            f.write(b"AAAAA")
        s, p = _listen("127.0.0.1")
        hdrs_seen: list[dict[str, str]] = []

        def srv():
            c, _ = s.accept()
            req = _read_http1(c)
            if req:
                hdrs_seen.append(req)
            # RFC 9110 §13.2.2 evaluates If-Modified-Since before Range.
            if req and "if-modified-since" in req:
                c.sendall(b"HTTP/1.1 304 Not Modified\r\nConnection: close\r\n\r\n")
            else:
                c.sendall(
                    b"HTTP/1.1 206 Partial Content\r\nContent-Range: bytes 5-9/10\r\n"
                    b"Content-Length: 5\r\nConnection: close\r\n\r\n11111"
                )
            c.close()

        t = threading.Thread(target=srv, daemon=True)
        t.start()
        proc = subprocess.run(
            [
                WGET_BIN,
                "--no-config",
                "--no-hsts",
                "--no-proxy",
                "--no-netrc",
                "-q",
                "--tries=1",
                "--timeout=2",
                "-P",
                d,
                "-c",
                "-N",
                f"http://127.0.0.1:{p}/file.txt",
            ],
            timeout=5,
        )
        t.join(timeout=3)
        s.close()
        body = b""
        if os.path.exists(fp):
            with open(fp, "rb") as f:
                body = f.read()
    has_both = bool(hdrs_seen and "if-modified-since" in hdrs_seen[0] and "range" in hdrs_seen[0])
    print(f"    sent_both_ims_and_range={has_both}, rc={proc.returncode}, file={body!r}")
    return has_both and proc.returncode == 0 and body == b"AAAAA"


# --- Cookies ---


def _cookie_req(s: socket.socket, port: int, d: str, path: str, set_cookie: str | None = None) -> str | None:
    seen: list[str | None] = []

    def srv():
        c, _ = s.accept()
        req = _read_http1(c)
        seen.append(req.get("cookie") if req else None)
        sc = f"Set-Cookie: {set_cookie}\r\n" if set_cookie else ""
        c.sendall(f"HTTP/1.1 200 OK\r\n{sc}Content-Length: 2\r\nConnection: close\r\n\r\nok".encode())
        c.close()

    t = threading.Thread(target=srv, daemon=True)
    t.start()
    jar = os.path.join(d, "cookies.txt")
    cmd = _base_cmd(os.path.join(d, "o")) + ["--keep-session-cookies", "--save-cookies", jar]
    if os.path.exists(jar):
        cmd.extend(["--load-cookies", jar])
    cmd.append(f"http://127.0.0.1:{port}{path}")
    subprocess.run(cmd, timeout=5)
    t.join(timeout=3)
    return seen[0] if seen else None


def cookie_path_prefix_leak() -> bool:
    """b150: Cookie with Path=/a leaks to sibling path /ab (RFC 6265 §5.1.4)."""
    s, p = _listen("127.0.0.1")
    with tempfile.TemporaryDirectory() as d:
        _cookie_req(s, p, d, "/a", "k=v1; Path=/a")
        sent = _cookie_req(s, p, d, "/ab")
    s.close()
    print(f"    GET /ab Cookie: {sent!r}")
    return sent == "k=v1"


def cookie_expires_overrides_max_age() -> bool:
    """b151: Past Expires overrides positive Max-Age=3600 and deletes cookie (RFC 6265 §5.3)."""
    s, p = _listen("127.0.0.1")
    with tempfile.TemporaryDirectory() as d:
        _cookie_req(s, p, d, "/a", "k=v1; Path=/a")
        _cookie_req(s, p, d, "/a", "k=v2; Path=/a; Expires=Thu, 01 Jan 1970 00:00:00 GMT; Max-Age=3600")
        sent = _cookie_req(s, p, d, "/a/sub")
    s.close()
    print(f"    GET /a/sub Cookie after Expires=1970; Max-Age=3600: {sent!r} (expected 'k=v2')")
    return sent != "k=v2"


def cookie_relative_path_dropped() -> bool:
    """b154: Relative Set-Cookie Path=other drops cookie instead of using default-path /a (RFC 6265 §5.2.4)."""
    s, p = _listen("127.0.0.1")
    with tempfile.TemporaryDirectory() as d:
        _cookie_req(s, p, d, "/a/page", "k=v3; Path=other")
        sent = _cookie_req(s, p, d, "/a/sub")
    s.close()
    print(f"    GET /a/sub Cookie after Path=other on /a/page: {sent!r} (expected 'k=v3')")
    return sent is None


def cookie_http_overwrites_secure() -> bool:
    """b157 (underspecified): Plain HTTP overwrites Secure cookie with non-Secure cookie (RFC 6265bis §5.6)."""
    s, p = _listen("127.0.0.1")
    with tempfile.TemporaryDirectory() as d:
        _cookie_req(s, p, d, "/a", "k=sec; Path=/a; Secure")
        _cookie_req(s, p, d, "/a", "k=v1; Path=/a")
        sent = _cookie_req(s, p, d, "/a/sub")
    s.close()
    print(f"    GET /a/sub Cookie after HTTP overwrite of Secure cookie: {sent!r}")
    return sent == "k=v1"


# --- HSTS ---


def _hsts_req(
    sock: socket.socket,
    ctx: ssl.SSLContext,
    url: str,
    hsts_path: str,
    out_path: str,
    extra_flags: list[str],
    sts_header: str | None = None,
) -> tuple[str, list[str]]:
    tr: list[str] = []

    def srv():
        c, _ = sock.accept()
        c.settimeout(2.0)
        is_tls = c.recv(1, socket.MSG_PEEK) == b"\x16"
        tr.append("TLS" if is_tls else "PLAIN")
        conn = ctx.wrap_socket(c, server_side=True) if is_tls else c
        _read_http1(conn)
        hdr = f"Strict-Transport-Security: {sts_header}\r\n" if sts_header else ""
        conn.sendall(f"HTTP/1.1 200 OK\r\n{hdr}Content-Length: 2\r\nConnection: close\r\n\r\nok".encode())
        conn.close()

    t = threading.Thread(target=srv, daemon=True)
    t.start()
    cmd = [
        WGET_BIN,
        "--no-config",
        "--no-proxy",
        "--no-netrc",
        "-q",
        "-O",
        out_path,
        "--tries=1",
        "--timeout=2",
        f"--hsts-file={hsts_path}",
    ] + extra_flags + [url]
    subprocess.run(cmd, timeout=5, preexec_fn=_set_safe_umask)
    t.join(timeout=3)
    entries = []
    if os.path.exists(hsts_path):
        with open(hsts_path, encoding="latin-1") as f:
            entries = [line for line in f.read().splitlines() if line and not line.startswith("#")]
    return (tr[0] if tr else "NONE"), entries


def hsts_same_second_update_dropped() -> bool:
    """b174: HSTS update within the same wall-clock second as the existing entry is silently dropped."""
    with tempfile.TemporaryDirectory() as d:
        ctx, cert = _make_ssl_ctx(d)
        s, p = _listen("127.0.0.1")
        hsts = os.path.join(d, "hsts")
        out = os.path.join(d, "o")
        # Align right after a second tick so both requests land in the same integer second.
        t0 = int(time.time())
        while int(time.time()) == t0:
            time.sleep(0.01)
        _hsts_req(s, ctx, f"https://localhost:{p}/1", hsts, out, [f"--ca-certificate={cert}"], "max-age=0")
        _, entries = _hsts_req(
            s, ctx, f"https://localhost:{p}/2", hsts, out, [f"--ca-certificate={cert}"], "max-age=3600"
        )
        s.close()
    print(f"    entries after same-second max-age=0 -> max-age=3600: {entries}")
    return bool(entries and entries[0].endswith("\t0"))


def hsts_max_age_zero_fails_to_clear() -> bool:
    """b176: Strict-Transport-Security: max-age=0 fails to clear an existing HSTS policy (RFC 6797 §6.1.1)."""
    with tempfile.TemporaryDirectory() as d:
        ctx, cert = _make_ssl_ctx(d)
        s, p = _listen("127.0.0.1")
        hsts = os.path.join(d, "hsts")
        out = os.path.join(d, "o")
        _hsts_req(s, ctx, f"https://localhost:{p}/1", hsts, out, [f"--ca-certificate={cert}"], "max-age=3600")
        time.sleep(1.1)
        _, entries = _hsts_req(
            s, ctx, f"https://localhost:{p}/2", hsts, out, [f"--ca-certificate={cert}"], "max-age=0"
        )
        tr, _ = _hsts_req(s, ctx, f"http://localhost:{p}/3", hsts, out, [f"--ca-certificate={cert}"])
        s.close()
    print(f"    after max-age=0 (next sec): entries={entries}, http:// transport={tr}")
    return tr == "TLS" and bool(entries and entries[0].endswith("\t3600"))


def hsts_diff_port_not_upgraded() -> bool:
    """b177: HSTS learned on localhost:P1 fails to upgrade http://localhost:P2 (RFC 6797 §8.2 / §8.3)."""
    with tempfile.TemporaryDirectory() as d:
        ctx, cert = _make_ssl_ctx(d)
        s1, p1 = _listen("127.0.0.1")
        s2, p2 = _listen("127.0.0.1")
        hsts = os.path.join(d, "hsts")
        out = os.path.join(d, "o")
        _hsts_req(s1, ctx, f"https://localhost:{p1}/1", hsts, out, [f"--ca-certificate={cert}"], "max-age=3600")
        tr, _ = _hsts_req(s2, ctx, f"http://localhost:{p2}/2", hsts, out, [f"--ca-certificate={cert}"])
        s1.close()
        s2.close()
    print(f"    http://localhost:{p2} transport after HSTS on :{p1}: {tr}")
    return tr == "PLAIN"


def hsts_duplicate_max_age_accepted() -> bool:
    """b179: Duplicate max-age directive accepted instead of ignored (RFC 6797 §6.1)."""
    with tempfile.TemporaryDirectory() as d:
        ctx, cert = _make_ssl_ctx(d)
        s, p = _listen("127.0.0.1")
        hsts = os.path.join(d, "hsts")
        out = os.path.join(d, "o")
        _, entries = _hsts_req(
            s,
            ctx,
            f"https://localhost:{p}/dup",
            hsts,
            out,
            [f"--ca-certificate={cert}"],
            "max-age=3600; max-age=7200",
        )
        s.close()
    print(f"    entries after duplicate max-age: {entries}")
    return bool(entries and entries[0].split()[-1] == "7200")


def hsts_stored_from_untrusted_cert() -> bool:
    """b183: HSTS policy stored from untrusted TLS cert under --no-check-certificate (RFC 6797 §8.1)."""
    with tempfile.TemporaryDirectory() as d:
        ctx, _ = _make_ssl_ctx(d)
        s, p = _listen("127.0.0.1")
        hsts = os.path.join(d, "hsts")
        out = os.path.join(d, "o")
        _, entries = _hsts_req(
            s, ctx, f"https://localhost:{p}/u", hsts, out, ["--no-check-certificate"], "max-age=3600"
        )
        s.close()
    print(f"    entries stored with --no-check-certificate: {entries}")
    return bool(entries and entries[0].split()[-1] == "3600")


# --- HTTP/1.0 vs HTTP/1.1 framing and persistence ---


def http_duplicate_content_length_truncates() -> bool:
    """b187: Conflicting duplicate Content-Length (3 and 5) silently truncates to 'hel' with exit 0 (RFC 9112 §6.3)."""
    s, p = _listen("127.0.0.1")

    def srv():
        c, _ = s.accept()
        _read_http1(c)
        c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\nContent-Length: 5\r\nConnection: close\r\n\r\nhello")
        c.close()

    t = threading.Thread(target=srv, daemon=True)
    t.start()
    with tempfile.TemporaryDirectory() as d:
        out = os.path.join(d, "o")
        proc = subprocess.run(_base_cmd(out) + [f"http://127.0.0.1:{p}/f"], timeout=5)
        body = b""
        if os.path.exists(out):
            with open(out, "rb") as f:
                body = f.read()
    t.join(timeout=3)
    s.close()
    print(f"    rc={proc.returncode}, saved={body!r} (expected non-zero exit)")
    return proc.returncode == 0


def http10_implicit_keepalive_reuse() -> bool:
    """b195: HTTP/1.0 response without Connection: keep-alive reuses TCP connection (RFC 9112 §9.3)."""
    s, p = _listen("127.0.0.1")
    reused: list[bool] = []

    def srv():
        c1, _ = s.accept()
        _read_http1(c1)
        c1.sendall(f"HTTP/1.0 302 Found\r\nLocation: http://127.0.0.1:{p}/next\r\nContent-Length: 0\r\n\r\n".encode())
        r, _, _ = select.select([c1, s], [], [], 2.0)
        if c1 in r:
            req2 = _read_http1(c1)
            reused.append(req2 is not None)
            if req2 is not None:
                c1.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: 2\r\n\r\nok")
        if s in r:
            c2, _ = s.accept()
            _read_http1(c2)
            reused.append(False)
            c2.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: 2\r\n\r\nok")
            c2.close()
        c1.close()

    t = threading.Thread(target=srv, daemon=True)
    t.start()
    with tempfile.TemporaryDirectory() as d:
        subprocess.run(_base_cmd(os.path.join(d, "o")) + [f"http://127.0.0.1:{p}/start"], timeout=5)
    t.join(timeout=3)
    s.close()
    print(f"    HTTP/1.0 reused TCP connection without Connection: keep-alive: {reused}")
    return bool(reused and reused[0])


def http10_chunked_decoded() -> bool:
    """b201: Transfer-Encoding: chunked accepted and decoded on HTTP/1.0 response (RFC 9112 §6.1)."""
    s, p = _listen("127.0.0.1")

    def srv():
        c, _ = s.accept()
        _read_http1(c)
        c.sendall(b"HTTP/1.0 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n")
        c.close()

    t = threading.Thread(target=srv, daemon=True)
    t.start()
    with tempfile.TemporaryDirectory() as d:
        out = os.path.join(d, "o")
        proc = subprocess.run(_base_cmd(out) + [f"http://127.0.0.1:{p}/f"], timeout=5)
        body = b""
        if os.path.exists(out):
            with open(out, "rb") as f:
                body = f.read()
    t.join(timeout=3)
    s.close()
    print(f"    HTTP/1.0 chunked rc={proc.returncode}, saved={body!r}")
    return proc.returncode == 0 and body == b"hello"


CASES = {
    "basic_auth_hostname_only_scope_leak": basic_auth_hostname_only_scope_leak,
    "auth_no_challenge_cross_host_leak": auth_no_challenge_cross_host_leak,
    "https_to_http_referer_leak": https_to_http_referer_leak,
    "cookie_path_prefix_leak": cookie_path_prefix_leak,
    "resume_200_corrupts_file": resume_200_corrupts_file,
    "http_duplicate_content_length_truncates": http_duplicate_content_length_truncates,
    "hsts_stored_from_untrusted_cert": hsts_stored_from_untrusted_cert,
    "hsts_diff_port_not_upgraded": hsts_diff_port_not_upgraded,
    "timestamping_truncated_304_exit0": timestamping_truncated_304_exit0,
    "resume_timestamping_ims_304_exit0": resume_timestamping_ims_304_exit0,
    "basic_auth_persists_after_digest": basic_auth_persists_after_digest,
    "hsts_max_age_zero_fails_to_clear": hsts_max_age_zero_fails_to_clear,
    "hsts_same_second_update_dropped": hsts_same_second_update_dropped,
    "cookie_expires_overrides_max_age": cookie_expires_overrides_max_age,
    "cookie_relative_path_dropped": cookie_relative_path_dropped,
    "hsts_duplicate_max_age_accepted": hsts_duplicate_max_age_accepted,
    "http10_implicit_keepalive_reuse": http10_implicit_keepalive_reuse,
    "http10_chunked_decoded": http10_chunked_decoded,
    "cookie_http_overwrites_secure": cookie_http_overwrites_secure,
}


def main() -> None:
    global WGET_BIN
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--wget", default="wget", help="path to wget binary")
    parser.add_argument("--case", choices=sorted(CASES))
    args = parser.parse_args()
    WGET_BIN = args.wget
    ver_out = subprocess.check_output([WGET_BIN, "--version"], text=True)
    print(ver_out.splitlines()[0])
    for name, case in CASES.items():
        if args.case and name != args.case:
            continue
        print(name)
        print("  BUG" if case() else "  OK")


if __name__ == "__main__":
    main()
