"""Minimal reproductions of what the FTP demo found, one function per case, without otchri.

Each case starts the server it is about with servers.py on a fresh directory (readme.txt and pub/notes.txt),
sends a few FTP commands over a plain socket, and checks the replies and the directory on disk. It prints BUG while
the server still behaves as found and OK once it does not. The bugs of ftpserverlib are not included, since they
need a Go server.

    .venv/bin/python demo/ftp/repro.py
    .venv/bin/python demo/ftp/repro.py --case stor_truncates_without_transfer

`--case NAME` runs one case.
"""

from __future__ import annotations

import argparse
import contextlib
import re
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path

SERVERS = Path(__file__).resolve().parent / "servers.py"
README = b"hello from the ftp demo\n"


@contextlib.contextmanager
def server(name: str, tmp: Path) -> Iterator[tuple[int, Path]]:
    """Start one of the demo's servers on a fresh directory; yield (control port, tester's directory)."""
    root = tmp / name
    home = root / "home" / "tester"
    (home / "pub").mkdir(parents=True)
    (home / "readme.txt").write_bytes(README)
    (home / "pub" / "notes.txt").write_text("notes\n")
    (root / "home" / "alice").mkdir()
    (root / "pub").mkdir()
    proc = subprocess.Popen([sys.executable, str(SERVERS), name, "--root", str(root)], stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True)
    try:
        line = proc.stdout.readline().split()
        if not line or line[0] != "LISTENING":
            sys.exit(f"{name} did not start")
        yield int(line[1]), home
    finally:
        proc.terminate()
        proc.wait()


class Ftp:
    """A bare FTP control connection: send one command, collect the replies up to a final one (or a timeout)."""

    def __init__(self, port: int):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.buf = b""
        self.closed = False
        self.greeting = self.replies()

    def _line(self, deadline: float) -> str | None:
        while b"\r\n" not in self.buf:
            left = deadline - time.monotonic()
            if left <= 0 or self.closed:
                return None
            self.sock.settimeout(left)
            try:
                chunk = self.sock.recv(4096)
            except TimeoutError:
                return None
            except OSError:
                chunk = b""
            if not chunk:
                self.closed = True
                return None
            self.buf += chunk
        line, self.buf = self.buf.split(b"\r\n", 1)
        return line.decode(errors="replace")

    def reply(self, timeout: float) -> str | None:
        """One reply (multi-line replies joined), or None on timeout or close."""
        deadline = time.monotonic() + timeout
        first = self._line(deadline)
        if first is None:
            return None
        lines = [first]
        if re.match(r"^\d{3}-", first):
            while (line := self._line(deadline)) is not None:
                lines.append(line)
                if line.startswith(first[:3] + " "):
                    break
        return " | ".join(lines)

    def replies(self, timeout: float = 1.0) -> list[str]:
        """Replies until a final one (2xx-5xx); a 1xx waits for more."""
        out = []
        while (r := self.reply(timeout)) is not None:
            out.append(r)
            if not r.startswith("1"):
                break
        return out

    def cmd(self, line: str, timeout: float = 1.0) -> list[str]:
        try:
            self.sock.sendall(line.encode() + b"\r\n")
        except OSError:
            self.closed = True
            return ["<closed>"]
        return self.replies(timeout) or (["<closed>"] if self.closed else ["<no reply>"])

    def pasv(self) -> socket.socket:
        """PASV, then connect to the address in the 227 reply."""
        r = self.cmd("PASV")[0]
        h1, h2, h3, h4, p1, p2 = re.search(r"(\d+),(\d+),(\d+),(\d+),(\d+),(\d+)", r).groups()
        return socket.create_connection((f"{h1}.{h2}.{h3}.{h4}", int(p1) * 256 + int(p2)), timeout=5)

    def login(self) -> None:
        self.cmd("USER tester")
        self.cmd("PASS secret")

    def close(self) -> None:
        self.sock.close()


def show(steps: list[tuple[str, list[str]]]) -> str:
    return "\n".join(f"{c:18} -> {' / '.join(r)}" for c, r in steps)


# --- cases: each returns (bug, what was observed) ------------------------------------------------------------------


def stor_truncates_without_transfer(tmp: Path) -> tuple[bool, str]:
    """STOR of an existing file, with no data connection: pyftpdlib empties the file anyway."""
    bugs, out = [], []
    for name in ("pyftpdlib", "twisted"):
        with server(name, tmp) as (port, root):
            ftp = Ftp(port)
            ftp.login()
            reply = ftp.cmd("STOR readme.txt", timeout=1.5)
            ftp.close()
            time.sleep(0.3)
            size = (root / "readme.txt").stat().st_size
            out.append(f"{name:13} STOR readme.txt -> {' / '.join(reply)}; readme.txt now {size} bytes "
                       f"(was {len(README)})")
            if size == 0:
                bugs.append(name)
    return bool(bugs), "\n".join(out)


def stor_truncates_when_data_connection_fails(tmp: Path) -> tuple[bool, str]:
    """PASV, STOR readme.txt, and the client never connects (a firewall, a crash): the file is emptied."""
    bugs, out = [], []
    for name in ("pyftpdlib", "twisted"):
        with server(name, tmp) as (port, root):
            ftp = Ftp(port)
            ftp.login()
            pasv = ftp.cmd("PASV")
            reply = ftp.cmd("STOR readme.txt", timeout=0.5)
            ftp.close()
            time.sleep(0.5)
            size = (root / "readme.txt").stat().st_size
            out.append(f"{name:13} PASV -> {pasv[0][:3]}, STOR readme.txt -> {' / '.join(reply)}, client "
                       f"disconnects; readme.txt now {size} bytes")
            if size == 0:
                bugs.append(name)
    return bool(bugs), "\n".join(out)


def pyftpdlib_150_without_final_reply(tmp: Path) -> tuple[bool, str]:
    """pyftpdlib: LIST with no PASV/PORT gets 150 and no final reply; the 226 comes after a later, unrelated PASV."""
    with server("pyftpdlib", tmp) as (port, _):
        ftp = Ftp(port)
        ftp.login()
        steps = [("LIST", ftp.cmd("LIST", timeout=5))]
        steps.append(("NOOP", ftp.cmd("NOOP")))
        data = ftp.pasv()
        steps.append(("PASV (connect)", ["227 ..."]))
        listing = data.recv(4096)
        data.close()
        steps.append(("PWD", ftp.cmd("PWD")))
        steps.append(("(next reply)", [ftp.reply(1.0) or "<none>"]))
        ftp.close()
    shown = show(steps) + f"\nthe listing went to the data connection opened for PASV: {listing[:40]!r}..."
    return steps[0][1] == ["150 File status okay. About to open data connection."], shown


def pyftpdlib_quit_keeps_connection(tmp: Path) -> tuple[bool, str]:
    """pyftpdlib: QUIT with an idle data connection open replies 221 and leaves the control connection open."""
    with server("pyftpdlib", tmp) as (port, _):
        ftp = Ftp(port)
        ftp.login()
        data = ftp.pasv()
        steps = [("PASV (connect)", ["227 ..."]), ("QUIT", ftp.cmd("QUIT"))]
        start = time.monotonic()
        late = ftp.reply(3.0)
        open_after = not ftp.closed
        steps.append(("(3 s later)", [f"control connection {'still open' if open_after else 'closed'}"
                                      + (f", then {late!r}" if late else "")]))
        steps.append(("NOOP", ftp.cmd("NOOP", timeout=1.0)))
        data.close()
        ftp.close()
    return open_after and time.monotonic() - start >= 3.0, show(steps)


def twisted_pass_after_login(tmp: Path) -> tuple[bool, str]:
    """Twisted: PASS while logged in replies 550 internal server error."""
    with server("twisted", tmp) as (port, _):
        ftp = Ftp(port)
        steps = [(c, ftp.cmd(c)) for c in ("USER tester", "PASS secret", "PASS secret", "PWD")]
        ftp.close()
    return "internal server error" in steps[2][1][0], show(steps)


def twisted_stor_reports_success_without_data(tmp: Path) -> tuple[bool, str]:
    """Twisted: STOR after a finished transfer, with no new PASV, empties the file and replies 226."""
    with server("twisted", tmp) as (port, root):
        ftp = Ftp(port)
        ftp.login()
        data = ftp.pasv()
        steps = [("PASV (connect)", ["227 ..."]), ("RETR readme.txt", ftp.cmd("RETR readme.txt"))]
        while data.recv(4096):
            pass
        data.close()
        steps.append(("STOR readme.txt", ftp.cmd("STOR readme.txt")))
        ftp.close()
        size = (root / "readme.txt").stat().st_size
    shown = f"{show(steps)}\nno data was sent; readme.txt now {size} bytes (was {len(README)})"
    return size == 0 and steps[-1][1][-1].startswith("226"), shown


def pyftpdlib_abor_keeps_queued_stor(tmp: Path) -> tuple[bool, str]:
    """pyftpdlib: ABOR replies 225 "No transfer to abort", but the next data connection completes the queued STOR."""
    with server("pyftpdlib", tmp) as (port, root):
        ftp = Ftp(port)
        ftp.login()
        steps = [(c, ftp.cmd(c)) for c in ("STOR readme.txt", "ABOR")]
        data = ftp.pasv()
        data.sendall(b"INJECTED")
        data.close()
        steps.append(("PASV (send data)", ["227 ...", *ftp.replies()]))
        ftp.close()
        content = (root / "readme.txt").read_bytes()
    return content == b"INJECTED", f"{show(steps)}\nreadme.txt now {content!r}"


CASES: dict[str, Callable[[Path], tuple[bool, str]]] = {
    f.__name__: f
    for f in (
        stor_truncates_without_transfer,
        stor_truncates_when_data_connection_fails,
        pyftpdlib_150_without_final_reply,
        pyftpdlib_quit_keeps_connection,
        twisted_pass_after_login,
        twisted_stor_reports_success_without_data,
        pyftpdlib_abor_keeps_queued_stor,
    )
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--case", choices=sorted(CASES))
    args = parser.parse_args()
    for name, case in CASES.items():
        if args.case and name != args.case:
            continue
        with tempfile.TemporaryDirectory(prefix="ftp-repro-") as tmp:
            bug, observed = case(Path(tmp))
        print(f"{'BUG' if bug else 'OK '}  {name}\n     " + observed.replace("\n", "\n     ") + "\n", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
