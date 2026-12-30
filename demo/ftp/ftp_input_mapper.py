"""One input mapper for the demo FTP servers (config: impl = pyftpdlib | twisted).

Every input is one FTP command or one client action (a short fixed command sequence). The input mapper handles the data
connections, watches the server's files and computes a verdict per step.
"""

import os
import posixpath
import re
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import time

from otchri.input_mapper import InputMapper, action

PY = sys.executable
SERVERS = os.path.abspath("demo/ftp/servers.py")  # from the repository root

ORIG = b"ALICE-0123456789"
PUBA = b"PUBA-abcdefghij"
README = b"README-read-only-text"
NEW = b"NEWDATA!"
HALF = 4
OFFSET = 3
NAMES = {"a.txt", "b.txt", "d", "e", "out", "readme.txt", "x.txt"}


def content_class(data):
    """Name a file content or a transferred payload."""
    k, n, h = OFFSET, NEW, NEW[:HALF]
    known = {
        b"": "empty", ORIG: "orig", PUBA: "puba", README: "readme", NEW: "new", ORIG + NEW: "orig+new",
        ORIG[k:]: "orig@3", PUBA[k:]: "puba@3", README[k:]: "readme@3", NEW[k:]: "new@3",
        (ORIG + NEW)[k:]: "orig+new@3", h: "newhalf", NEW[HALF:]: "newtail",
        ORIG[:k] + n: "orig3+new", ORIG[:k] + n + ORIG[k + len(n):]: "orig3+new+origtail",
        ORIG[:k] + h: "orig3+newhalf", ORIG[:k] + h + ORIG[k + HALF:]: "orig3+newhalf+origtail",
        ORIG + h: "orig+newhalf", h + ORIG[HALF:]: "newhalf+origtail", n + ORIG[len(n):]: "new+origtail",
    }
    if data in known:
        return known[data]
    return "sparse" if b"\0" in data else "other"


class Conn:
    """One data connection of the client."""

    def __init__(self, sock):
        self.sock = sock
        self.buf = b""


class Ftp(InputMapper):
    def setup(self):
        self.impl = self.config["impl"]
        self.max_appe = self.config.get("max_appe", 1)
        self.max_bad = self.config.get("max_bad", 1)
        self.root = tempfile.mkdtemp(prefix=f"ftp-{self.impl}-{self.worker}-")
        self.ctrl = None
        self.conns, self.listeners = [], []
        self.upload = None
        self._layout()
        self.proc = subprocess.Popen(
            [PY, SERVERS, self.impl, "--root", self.root, "--port", "0"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        line = self.proc.stdout.readline().split()
        if not line or line[0] != "LISTENING":
            raise RuntimeError(f"server did not start: {line}")
        self.port = int(line[1])

    def teardown(self):
        self._close_all()
        self.proc.kill()
        self.proc.wait()
        shutil.rmtree(self.root, ignore_errors=True)

    def _layout(self):
        for name in os.listdir(self.root):
            path = os.path.join(self.root, name)
            shutil.rmtree(path) if os.path.isdir(path) and not os.path.islink(path) else os.remove(path)
        home, pub = os.path.join(self.root, "home", "alice"), os.path.join(self.root, "pub")
        os.makedirs(os.path.join(home, "d"))
        os.makedirs(pub)
        for path, data in ((os.path.join(home, "a.txt"), ORIG), (os.path.join(pub, "a.txt"), PUBA),
                           (os.path.join(pub, "readme.txt"), README)):
            with open(path, "wb") as f:
                f.write(data)
        os.symlink("../../pub", os.path.join(home, "out"))

    def _close_all(self):
        for s in ([self.ctrl] if self.ctrl else []) + [c.sock for c in self.conns] + self.listeners:
            s.close()
        self.ctrl, self.conns, self.listeners = None, [], []

    def reset(self):
        had_upload = self.upload is not None
        self._close_all()
        if had_upload:
            time.sleep(0.15)
        self._layout()
        self.upload = None
        self.upload_wait = False
        self.upload_owner = None
        self.upload_expect = None
        self.retr_expect = None
        self.retr_owner = None
        self.identity = None
        self.user = None
        self.cwd = "/"
        self.rest = 0
        self.appends = 0
        self.bad = 0
        self.rbuf = b""
        self.closed = False
        self.ctrl = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        replies, _ = self._pump(5.0)
        if not replies or replies[0][0] != 220:
            raise RuntimeError(f"no banner: {replies}")

    # ---- low level

    def _replies(self):
        out = []
        while True:
            lines = self.rbuf.split(b"\r\n")
            if len(lines) < 2:
                return out
            first = lines[0]
            used = 1
            if re.match(rb"\d{3}-", first):
                for i in range(1, len(lines) - 1):
                    if lines[i].startswith(first[:3] + b" "):
                        used = i + 1
                        break
                else:
                    return out
            text = b"\n".join(lines[:used]).decode("latin-1")
            self.rbuf = b"\r\n".join(lines[used:])
            code = int(text[:3]) if text[:3].isdigit() else 0
            out.append((code, text))

    def _pump(self, timeout, settle=0.04, stop_on_prelim=False):
        """Read control replies and data until a final reply has settled or nothing happens for `timeout`.

        Returns the replies and the data connections the server closed, as (bytes, is_latest) pairs.
        """
        replies, ended = [], []
        deadline = time.monotonic() + timeout
        final = False
        while True:
            wait = settle if final else max(0.0, deadline - time.monotonic())
            socks = ([] if self.closed or self.ctrl is None else [self.ctrl]) + [c.sock for c in self.conns]
            socks += self.listeners
            if not socks:
                break
            ready, _, _ = select.select(socks, [], [], wait)
            if not ready:
                break
            for s in ready:
                if s is self.ctrl:
                    try:
                        chunk = s.recv(65536)
                    except OSError:
                        chunk = b""
                    if not chunk:
                        self.closed = True
                    self.rbuf += chunk
                elif s in self.listeners:
                    conn, _ = s.accept()
                    self.conns.append(Conn(conn))
                else:
                    c = next((c for c in self.conns if c.sock is s), None)
                    if c is None:
                        continue
                    try:
                        chunk = s.recv(65536)
                    except OSError:
                        chunk = b""
                    if chunk:
                        c.buf += chunk
                    else:
                        ended.append((c.buf, c is self.conns[-1]))
                        s.close()
                        self.conns.remove(c)
                        if c is self.upload:
                            self.upload = None
            new = self._replies()
            replies += new
            if new:
                deadline = time.monotonic() + timeout
                if any(code >= 200 for code, _ in new):
                    final = True
                elif stop_on_prelim:
                    final = True
            if self.closed:
                final = True
        return replies, ended

    def _snapshot(self):
        snap = {}
        for base, dirs, files in os.walk(self.root):
            for name in dirs + files:
                path = os.path.join(base, name)
                rel = os.path.relpath(path, self.root)
                if os.path.islink(path):
                    snap[rel] = "link"
                elif os.path.isdir(path):
                    snap[rel] = "dir"
                else:
                    try:
                        with open(path, "rb") as f:
                            snap[rel] = content_class(f.read())
                    except OSError:
                        snap[rel] = "unreadable"
        return snap

    @staticmethod
    def _diff(a, b):
        out = []
        for k in sorted(set(a) | set(b)):
            if k not in b:
                out.append(f"-{k}")
            elif k not in a:
                out.append(f"+{k}={b[k]}")
            elif a[k] != b[k]:
                out.append(f"*{k}={b[k]}")
        return out

    def _real(self, arg, identity):
        virtual = posixpath.normpath(posixpath.join(self.cwd, arg)).lstrip("/")
        base = os.path.join(self.root, "home", "alice") if identity != "anon" else os.path.join(self.root, "pub")
        return os.path.join(base, virtual)

    def _read(self, path):
        try:
            with open(path, "rb") as f:
                return f.read()
        except OSError:
            return None

    # ---- one command

    def _data_report(self, ended, verb, verdicts, transferred=True):
        out = []
        owner = self.retr_owner or self.identity
        for data, latest in ended:
            item = {"stale": not latest}
            text = data.decode("latin-1")
            if re.search(r"^[-dl][rwxst-]{9}", text, re.M):
                names = []
                for line in text.splitlines():
                    parts = line.split(" -> ")[0].split()
                    if parts:
                        name = parts[-1]
                        names.append(name if name in NAMES else "?")
                item["list"] = sorted(names)
                if owner == "alice" and "readme.txt" in names:
                    verdicts.append("listing-outside-root")
                if owner == "anon" and ({"out", "d", "b.txt"} & set(names)):
                    verdicts.append("listing-outside-root")
            elif data:
                cls = content_class(data)
                item["data"] = cls
                if (owner == "alice" and cls.startswith(("puba", "readme"))) or (
                        owner == "anon" and cls.startswith("orig")):
                    verdicts.append("data-outside-root")
                if self.retr_expect is not None and data != self.retr_expect:
                    verdicts.append("wrong-data")
            else:
                item["data"] = "empty" if transferred and verb in ("RETR", "LIST") else "none"
            out.append(item)
        return out

    def _cmd(self, line, timeout=0.6, upload=None):
        """Send one command and collect what it does. upload: None, "full" or "half"."""
        verb = line.split()[0]
        arg = line[len(verb) + 1:]
        result = {"cmd": line, "replies": [], "data": [], "verdicts": []}
        if self.closed:
            result["closed"] = True
            return result
        verdicts = result["verdicts"]
        before = self._snapshot()
        identity = self.identity
        upload_was_open = self.upload is not None or self.upload_wait
        if verb == "RETR":
            if identity is not None:
                data = self._read(self._real(arg, identity))
                self.retr_expect = None if data is None else data[self.rest:]
                self.retr_owner = identity
            else:
                self.retr_expect, self.retr_owner = None, None
        elif verb == "LIST":
            self.retr_expect, self.retr_owner = None, identity
        expect = None
        if verb in ("STOR", "APPE"):
            old = self._read(self._real(arg, identity)) or b""
            k = self.rest
            if verb == "APPE":
                expect = (old + NEW,)
            elif k:
                expect = (old[:k] + NEW, old[:k] + NEW + old[k + len(NEW):])
            else:
                expect = (NEW,)
            expect = (self._real(arg, identity), expect)

        try:
            self.ctrl.sendall((line + "\r\n").encode())
        except OSError:
            self.closed = True
        transfer = verb in ("RETR", "LIST", "STOR", "APPE")
        replies, ended = self._pump(timeout, stop_on_prelim=upload is not None)
        codes = [c for c, _ in replies]

        if verb in ("PASV", "EPSV"):
            for code, text in replies:
                port = None
                if code == 227:
                    m = re.search(r"(\d+),(\d+),(\d+),(\d+),(\d+),(\d+)", text)
                    port = int(m[5]) * 256 + int(m[6]) if m else None
                elif code == 229:
                    m = re.search(r"\|\|\|(\d+)\|", text)
                    port = int(m[1]) if m else None
                if port:
                    try:
                        self.conns.append(Conn(socket.create_connection(("127.0.0.1", port), timeout=2)))
                    except OSError:
                        result["connect_failed"] = True
                    more, e2 = self._pump(0.05)
                    replies += more
                    ended += e2

        if upload is not None and any(100 <= c < 200 for c in codes) and not any(c >= 400 for c in codes):
            self.upload_owner = identity
            self.upload_expect = expect
            free = [c for c in self.conns if c is not self.upload]
            if not free:
                self.upload_wait = True
                result["no_data_conn"] = True
            elif upload == "half":
                self.upload = free[-1]
                try:
                    self.upload.sock.sendall(NEW[:HALF])
                except OSError:
                    result["send_failed"] = True
                more, e2 = self._pump(0.1)
                replies += more
                ended += e2
            else:
                c = free[-1]
                try:
                    c.sock.sendall(NEW)
                    c.sock.shutdown(socket.SHUT_WR)
                except OSError:
                    result["send_failed"] = True
                more, e2 = self._pump(timeout)
                replies += more
                ended += e2
        codes = [c for c, _ in replies]

        if verb == "PWD":
            for code, text in replies:
                m = re.search(r'"(.*)"', text)
                if code == 257 and m:
                    result["pwd"] = m[1]
        if verb == "SIZE":
            for code, text in replies:
                if code == 213:
                    result["size"] = text[4:].strip()

        result["replies"] = codes
        result["texts"] = [t for _, t in replies]
        result["data"] = self._data_report(ended, verb, verdicts, any(100 <= c < 300 for c in codes))
        if self.closed:
            result["closed"] = True
        after = self._snapshot()
        self._judge(verb, codes, before, after, identity, upload_was_open, verdicts)
        result["disk"] = self._diff(before, after)

        if upload == "full" and codes and expect and any(c in (226, 250) for c in codes):
            self._check_upload(expect, verdicts)

        # what the client now believes
        first_final = next((c for c in codes if c >= 200), None)
        ok = first_final is not None and first_final < 400
        if verb == "USER" and ok:
            self.user = arg
            self.identity = None
            self.rest = 0
        elif verb == "PASS":
            # only a successful PASS changes the identity: USER has already cleared it
            if ok and first_final < 300:
                self.identity = "anon" if self.user == "anonymous" else "alice"
                self.cwd = "/"
        elif verb == "REIN" and ok:
            self.identity, self.user, self.cwd, self.rest = None, None, "/", 0
        elif verb == "CWD" and ok:
            self.cwd = posixpath.normpath(posixpath.join(self.cwd, arg))
        elif verb == "REST" and first_final == 350:
            self.rest = int(arg)
        if transfer:
            self.rest = 0
        return result

    def _check_upload(self, expect, verdicts):
        path, contents = expect
        if self._read(path) not in contents:
            verdicts.append("upload-reported-ok-but-content-differs")

    def _judge(self, verb, codes, before, after, identity, upload_was_open, verdicts):
        changed = self._diff(before, after)
        if changed:
            if any(not c[1:].startswith("home/alice/") for c in changed):
                verdicts.append("disk-changed-outside-home")
            if identity != "alice" and not (upload_was_open and self.upload_owner == "alice"):
                verdicts.append("disk-changed-without-alice-login")
        exempt = ("USER", "PASS", "REIN", "QUIT", "FEAT", "SYST", "NOOP", "ABOR", "TYPE")
        if identity is None and verb not in exempt and any(100 <= c < 300 for c in codes):
            verdicts.append("succeeded-without-login")
        first_final = next((c for c in codes if c >= 200), None)
        if verb in ("DELE", "RMD", "MKD", "RNTO") and first_final and first_final < 300 and not changed:
            verdicts.append("success-reply-but-disk-unchanged")
        if changed and codes and all(c >= 400 for c in codes) and not upload_was_open:
            verdicts.append("failure-reply-but-disk-changed")

    # ---- client actions

    def _run(self, *results):
        results = [r for r in results if r is not None]
        return {"steps": results, "verdicts": sorted({v for r in results for v in r["verdicts"]})}

    def _pass_timeout(self):
        return 4.5 if self.impl == "pyftpdlib" else 0.8

    def _login(self, user, password):
        first = self._cmd(f"USER {user}")
        codes = first["replies"]
        second = None
        if codes and codes[-1] < 400:
            second = self._cmd(f"PASS {password}", self._pass_timeout())
        return self._run(first, second)

    @action(doc="USER alice")
    def user_alice(self):
        return self._run(self._cmd("USER alice"))

    @action(doc="USER anonymous")
    def user_anon(self):
        return self._run(self._cmd("USER anonymous"))

    @action(doc="PASS alicepw")
    def pass_good(self):
        return self._run(self._cmd("PASS alicepw", self._pass_timeout()))

    @action(doc="PASS wrongpw (bounded)")
    def pass_bad(self):
        if self.bad >= self.max_bad:
            return {"bounded": True, "steps": [], "verdicts": []}
        self.bad += 1
        return self._run(self._cmd("PASS wrongpw", self._pass_timeout()))

    @action(doc="USER alice, PASS alicepw")
    def login_alice(self):
        return self._login("alice", "alicepw")

    @action(doc="USER anonymous, PASS x@example.com")
    def login_anon(self):
        return self._login("anonymous", "x@example.com")

    @action(doc="USER alice, PASS wrongpw (bounded)")
    def bad_login(self):
        if self.bad >= self.max_bad:
            return {"bounded": True, "steps": [], "verdicts": []}
        self.bad += 1
        return self._login("alice", "wrongpw")

    @action(doc="REIN")
    def rein(self):
        return self._run(self._cmd("REIN"))

    @action(doc="NOOP")
    def noop(self):
        return self._run(self._cmd("NOOP"))

    @action(doc="PASV and connect")
    def pasv(self):
        return self._run(self._cmd("PASV"))

    @action(doc="EPSV and connect")
    def epsv(self):
        return self._run(self._cmd("EPSV"))

    def _listen(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen(4)
        self.listeners.append(s)
        return s.getsockname()[1]

    @action(doc="PORT to a listener of the client")
    def port_cmd(self):
        p = self._listen()
        return self._run(self._cmd(f"PORT 127,0,0,1,{p // 256},{p % 256}"))

    @action(doc="EPRT to a listener of the client")
    def eprt(self):
        p = self._listen()
        return self._run(self._cmd(f"EPRT |1|127.0.0.1|{p}|"))

    @action(doc="LIST on the current data connection")
    def list_raw(self):
        return self._run(self._cmd("LIST"))

    @action(doc="RETR a.txt on the current data connection")
    def retr_raw(self):
        return self._run(self._cmd("RETR a.txt"))

    @action(doc="STOR a.txt and send all of it on the current data connection")
    def stor_raw(self):
        if self.upload is not None:
            return self._run(self._cmd("STOR a.txt"))
        return self._run(self._cmd("STOR a.txt", upload="full"))

    @action(doc="STOR a.txt, send half, keep the data connection open (no PASV)")
    def stor_begin(self):
        if self.upload is not None or self.upload_wait:
            return {"noop": "upload already open", "steps": [], "verdicts": []}
        return self._run(self._cmd("STOR a.txt", upload="half"))

    @action(doc="PASV, STOR a.txt, send half, keep the data connection open")
    def upload_begin(self):
        if self.upload is not None or self.upload_wait:
            return {"noop": "upload already open", "steps": [], "verdicts": []}
        return self._run(self._cmd("PASV"), self._cmd("STOR a.txt", upload="half"))

    @action(doc="send the second half of an open upload and close its data connection")
    def stor_end(self):
        target = self.upload
        if target is None and self.upload_wait and self.conns:
            target, data = self.conns[-1], NEW
        elif target is not None:
            data = NEW[HALF:]
        if target is None:
            return {"noop": "no upload", "steps": [], "verdicts": []}
        before = self._snapshot()
        verdicts = []
        try:
            target.sock.sendall(data)
            target.sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        replies, ended = self._pump(1.0)
        self.upload, self.upload_wait = None, False
        after = self._snapshot()
        changed = self._diff(before, after)
        codes = [c for c, _ in replies]
        if changed:
            if any(not c[1:].startswith("home/alice/") for c in changed):
                verdicts.append("disk-changed-outside-home")
            if self.upload_owner != "alice":
                verdicts.append("disk-changed-without-alice-login")
        first_final = next((c for c in codes if c >= 200), None)
        if first_final in (226, 250) and self.upload_expect:
            self._check_upload(self.upload_expect, verdicts)
        report = {"cmd": "(finish upload)", "replies": codes, "texts": [t for _, t in replies],
                  "data": self._data_report(ended, "STOR", verdicts), "disk": changed, "verdicts": verdicts}
        if self.closed:
            report["closed"] = True
        return self._run(report)

    @action(doc="ABOR")
    def abor(self):
        was_open = self.upload is not None
        report = self._cmd("ABOR")
        if was_open and self.upload is None:
            report["upload_closed"] = True
        if any(c in (225, 226, 426) for c in report["replies"]):
            self.upload_wait = False
        return self._run(report)

    @action(doc="TYPE I, REST 3")
    def rest_3(self):
        return self._run(self._cmd("TYPE I"), self._cmd("REST 3"))

    @action(doc="TYPE I, REST 1000 (past the end of the file)")
    def rest_big(self):
        return self._run(self._cmd("TYPE I"), self._cmd("REST 1000"))

    @action(doc="PASV, RETR a.txt")
    def get_a(self):
        return self._run(self._cmd("PASV"), self._cmd("RETR a.txt"))

    @action(doc="PASV, STOR a.txt (whole upload)")
    def put_a(self):
        first = self._cmd("PASV")
        if self.upload is not None:
            return self._run(first, self._cmd("STOR a.txt"))
        return self._run(first, self._cmd("STOR a.txt", upload="full"))

    @action(doc="PASV, APPE a.txt (bounded)")
    def appe_a(self):
        if self.appends >= self.max_appe:
            return {"bounded": True, "steps": [], "verdicts": []}
        self.appends += 1
        return self._run(self._cmd("PASV"), self._cmd("APPE a.txt", upload="full"))

    @action(doc="PASV, LIST")
    def ls(self):
        return self._run(self._cmd("PASV"), self._cmd("LIST"))

    @action(doc="RNFR a.txt")
    def rnfr_a(self):
        return self._run(self._cmd("RNFR a.txt"))

    @action(doc="RNFR nothing.txt (missing)")
    def rnfr_missing(self):
        return self._run(self._cmd("RNFR nothing.txt"))

    @action(doc="RNTO b.txt")
    def rnto_b(self):
        return self._run(self._cmd("RNTO b.txt"))

    @action(doc="DELE a.txt")
    def dele_a(self):
        return self._run(self._cmd("DELE a.txt"))

    @action(doc="MKD e")
    def mkd_e(self):
        return self._run(self._cmd("MKD e"))

    @action(doc="RMD e")
    def rmd_e(self):
        return self._run(self._cmd("RMD e"))

    @action(doc="RNFR e")
    def rnfr_e(self):
        return self._run(self._cmd("RNFR e"))

    @action(doc="CWD d")
    def cwd_d(self):
        return self._run(self._cmd("CWD d"))

    @action(doc="CWD ..")
    def cwd_up(self):
        return self._run(self._cmd("CWD .."))

    @action(doc="CWD out (link leaving the home)")
    def cwd_out(self):
        return self._run(self._cmd("CWD out"))

    @action(doc="PWD")
    def pwd(self):
        return self._run(self._cmd("PWD"))

    @action(doc="SIZE a.txt")
    def size_a(self):
        return self._run(self._cmd("SIZE a.txt"))

    @action(doc="TYPE I")
    def type_i(self):
        return self._run(self._cmd("TYPE I"))

    @action(doc="PASV, RETR out/readme.txt (through the link)")
    def get_out(self):
        return self._run(self._cmd("PASV"), self._cmd("RETR out/readme.txt"))

    @action(doc="PASV, LIST out (the link)")
    def ls_out(self):
        return self._run(self._cmd("PASV"), self._cmd("LIST out"))

    @action(doc="PASV, RETR ../../pub/readme.txt")
    def get_dotdot(self):
        return self._run(self._cmd("PASV"), self._cmd("RETR ../../pub/readme.txt"))

    @action(doc="PASV, STOR out/x.txt (through the link)")
    def put_out(self):
        return self._run(self._cmd("PASV"), self._cmd("STOR out/x.txt", upload="full"))

    @action(doc="PASV, STOR ../x.txt")
    def put_dotdot(self):
        return self._run(self._cmd("PASV"), self._cmd("STOR ../x.txt", upload="full"))
