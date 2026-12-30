"""GNU cat as a streaming filter, run inside a bubblewrap sandbox.

Sandbox: no network, no host files (only a read-only /usr, a private tmpfs /tmp, /proc and /dev), empty
environment, new session, killed with its parent. cat gets no file arguments, only the flags from the config
and what this input mapper writes to its stdin.

Inputs are stdin events (a full line, a blank line, a partial line without a newline, a line of non-printing
bytes, a CRLF line, end of input) and one stdout event: the reader of cat's stdout going away.
Time is abstracted by a fixed settle window: a write counts as handled once cat has consumed the pipe and its
stdout has been quiet for SETTLE seconds.
"""
import contextlib
import fcntl
import os
import select
import struct
import subprocess
import termios
import time

from otchri.input_mapper import InputMapper, action

SETTLE = 0.03
BWRAP = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
         "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
         "--symlink", "usr/bin", "/bin", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--chdir", "/tmp"]


def pending(fd):
    """Bytes written to a pipe and not yet read by the other side."""
    return struct.unpack("i", fcntl.ioctl(fd, termios.FIONREAD, b"\0\0\0\0"))[0]


class Cat(InputMapper):
    def setup(self):
        self.flags = list(self.config.get("flags", []))
        self.proc = None

    def reset(self):
        self._kill()
        self.proc = subprocess.Popen(BWRAP + ["/usr/bin/cat", *self.flags], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        for f in (self.proc.stdout, self.proc.stderr):
            os.set_blocking(f.fileno(), False)
        self.stdin_closed = False
        self.reader_open = True

    def teardown(self):
        self._kill()

    def _kill(self):
        if self.proc is not None:
            self.proc.kill()
            self.proc.wait()
            for f in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
                if f is not None and not f.closed:
                    f.close()
            self.proc = None

    def _obs(self, stdin, out=b"", err=b"", exit_code=None):
        return {"stdin": stdin, "reader": "open" if self.reader_open else "closed",
                "out": out.decode("latin-1"), "err": err.decode("latin-1"), "exit": exit_code}

    def _exit_code(self, wait):
        try:
            return self.proc.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            return None

    def _read(self, wait_for_exit=False):
        """Everything cat wrote to stdout and stderr, once both have been quiet for SETTLE seconds.

        :return: out, err, and whether cat closed its stderr (it is gone or going).
        """
        out, err, gone = b"", b"", False
        fds = {self.proc.stderr.fileno(): "err"}
        if self.reader_open:
            fds[self.proc.stdout.fileno()] = "out"
        deadline = time.monotonic() + (3.0 if wait_for_exit else 0)
        while fds:
            ready, _, _ = select.select(list(fds), [], [], SETTLE)
            for fd in ready:
                chunk = os.read(fd, 65536)
                if chunk:
                    if fds[fd] == "out":
                        out += chunk
                    else:
                        err += chunk
                else:  # EOF on this stream: cat has closed it
                    gone = gone or fds[fd] == "err"
                    del fds[fd]
            if not ready and not (wait_for_exit and time.monotonic() < deadline):
                break
        return out, err, gone

    def _write(self, data):
        if self.stdin_closed or self.proc.poll() is not None:
            return self._obs("closed", exit_code=self._exit_code(1))
        fd = self.proc.stdin.fileno()
        try:
            self.proc.stdin.write(data)
        except BrokenPipeError:
            return self._obs("closed", exit_code=self._exit_code(1))
        deadline = time.monotonic() + 3.0
        while pending(fd) and time.monotonic() < deadline:  # cat has not read it yet
            time.sleep(0.001)
        out, err, gone = self._read()
        return self._obs("dead" if gone else "open", out, err, self._exit_code(3) if gone else None)

    @action(doc="send the line 'abc' with its newline")
    def line(self):
        return self._write(b"abc\n")

    @action(doc="send an empty line (just a newline)")
    def blank(self):
        return self._write(b"\n")

    @action(doc="send 'abc' without a newline")
    def partial(self):
        return self._write(b"abc")

    @action(doc="send a line with a tab, a CR, a control character and a UTF-8 letter, then a newline")
    def special(self):
        return self._write(b"a\tb\r\x01\xc3\xa9\n")

    @action(doc="send a CRLF line, an 'empty' line that holds a carriage return")
    def crblank(self):
        return self._write(b"\r\n")

    @action(doc="the reader of cat's stdout goes away (close our end of the stdout pipe)")
    def drop_reader(self):
        if self.reader_open:
            self.proc.stdout.close()
            self.reader_open = False
        return self._obs("closed" if self.stdin_closed else "open", exit_code=self.proc.poll())

    @action(doc="close stdin (end of input) and wait for cat to exit")
    def eof(self):
        if self.stdin_closed or self.proc.poll() is not None:  # already closed, or cat is gone
            return self._obs("closed", exit_code=self._exit_code(1))
        with contextlib.suppress(BrokenPipeError):
            self.proc.stdin.close()
        self.stdin_closed = True
        out, err, _ = self._read(wait_for_exit=True)
        code = self._exit_code(3)
        return self._obs("eof", out, err, code if code is not None else "running")
