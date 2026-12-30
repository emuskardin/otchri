"""GNU Emacs (-Q -nw) driven by key presses, inside a bubblewrap sandbox.

Sandbox: no network, no host files (read-only /usr, a private tmpfs /tmp and HOME, /proc, /dev), empty
environment. The only thing shared with the host is a private directory that holds Emacs's server socket.
The inputs are single keys written to the pty Emacs runs in, so Emacs sees what a terminal would send.
No input opens a file or a shell; the sandbox is there for the keys that could (C-x C-f, M-!, ...).

State is read through the server socket with `emacsclient` (outside the sandbox, talking to the socket only):
`otchri-state` in INIT returns the state of *scratch* as JSON. A step is done when Emacs has taken the key off
the pty (no unread input on the slave side), has been left alone for QUIET seconds, and two reads of the state,
SETTLE seconds apart, agree. These windows are how time is abstracted away.

A key is written only when Emacs is idle (asleep, no CPU use for a few samples): C-g becomes SIGINT at once, so a C-g
written while Emacs still finishes the previous `emacsclient` request quits that request (`Quit emacsclient request`,
the key lost) or, more rarely, leaves Emacs not answering its socket. The first is detected and the key is sent
again; the second raises, so it never becomes an output symbol.

A key sequence that is not complete yet (after C-x, say) is read from `this-command-keys-vector`, field
`pending`. The echo area is not used for it: Emacs shows `C-x-` only if a `sit-for` of `echo-keystrokes` seconds
right after the key is not interrupted, and every `emacsclient` request interrupts it, so under load the echo came
out in some runs and not in others (a stored run of `a C-c` once lacked it among seven that had it).
`echo-keystrokes` is 0, so Emacs never echoes an unfinished sequence, nor the echo of a finished one.

TERM is vt100: for xterm-like terminals Emacs asks the terminal about its capabilities and waits about 2 seconds
for an answer that a bare pty never gives, which made every reset take 2.1 s instead of 0.13 s.

config: {"text": initial text of *scratch* (default empty), "read_only": make *scratch* read-only (default false).
A read-only buffer keeps text, point and mark fixed, which isolates the key machine (prefixes, isearch) from the
editing state.} `search-nonincremental-instead` is nil: with it, `C-s RET` opens a minibuffer whose contents grow.
"""
import contextlib
import fcntl
import json
import os
import pty
import select
import shutil
import signal
import struct
import subprocess
import tempfile
import termios
import threading
import time
from pathlib import Path

from otchri.input_mapper import InputMapper, action

IDLE_TIMEOUT = 5.0
IDLE_SAMPLES = 3
RESENDS = 5
QUIET = 0.04
SETTLE = 0.03
READY_TIMEOUT = 15.0
STEP_TIMEOUT = 5.0
BWRAP = ["bwrap", "--unshare-all", "--die-with-parent", "--clearenv",
         "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
         "--symlink", "usr/bin", "/bin", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
         "--setenv", "HOME", "/tmp", "--setenv", "TERM", "vt100", "--chdir", "/tmp"]

INIT = r"""
(setq inhibit-startup-screen t
      inhibit-startup-echo-area-message (user-login-name)
      initial-scratch-message nil
      initial-major-mode 'fundamental-mode
      make-backup-files nil auto-save-default nil auto-save-list-file-prefix nil create-lockfiles nil
      echo-keystrokes 0
      ring-bell-function 'ignore
      ;; RET on an empty search string would open a minibuffer ("Search: ") for a non-incremental search, whose
      ;; contents grow without bound: another feature, not part of the isearch machine.
      search-nonincremental-instead nil
      server-socket-dir "/sock" server-name "srv")
(require 'json)
(defun otchri-state ()
  (let ((b (get-buffer "*scratch*")))
    (json-encode
     `((msg . ,(let ((m (current-message))) (and m (substring-no-properties m))))
       (minibuffer . ,(minibuffer-depth))
       (pending . ,(let ((v (this-command-keys-vector))) (and (> (length v) 0) (key-description v))))
       (text . ,(with-current-buffer b (buffer-substring-no-properties (point-min) (point-max))))
       (point . ,(with-current-buffer b (point)))
       (line . ,(with-current-buffer b (line-number-at-pos)))
       (mark . ,(with-current-buffer b (if mark-active t :json-false)))
       (modified . ,(with-current-buffer b (if (buffer-modified-p) t :json-false)))
       (isearch . ,(with-current-buffer b (if (bound-and-true-p isearch-mode) t :json-false)))
       (isearch_string . ,(with-current-buffer b (and (bound-and-true-p isearch-mode) isearch-string)))
       (isearch_success . ,(with-current-buffer b (if isearch-success t :json-false)))
       (isearch_wrapped . ,(with-current-buffer b (if isearch-wrapped t :json-false)))
       (isearch_forward . ,(with-current-buffer b (if isearch-forward t :json-false)))))))
(with-current-buffer "*scratch*"
  (fundamental-mode)
  (erase-buffer)
  (insert %(text)s)
  (goto-char (point-min))
  (set-buffer-modified-p nil)
  (setq buffer-read-only %(read_only)s))
(server-start)
"""


def unread(fd):
    """Bytes in the input queue of a tty that its reader has not taken yet."""
    return struct.unpack("i", fcntl.ioctl(fd, termios.FIONREAD, b"\0\0\0\0"))[0]


class Emacs(InputMapper):
    def setup(self):
        self.text = self.config.get("text", "")
        self.read_only = bool(self.config.get("read_only", False))
        self.base = tempfile.mkdtemp(prefix=f"otchri-emacs-w{self.worker}-")
        self.proc = None
        self.master = None
        self.slave = None
        self.stop_drain = threading.Event()

    def teardown(self):
        self._stop()
        shutil.rmtree(self.base, ignore_errors=True)

    # ---- process -------------------------------------------------------------------------------------------
    def _stop(self):
        self.stop_drain.set()
        if self.proc is not None:
            self.proc.kill()
            self.proc.wait()
            self.proc = None
        for name in ("slave", "master"):
            fd = getattr(self, name)
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
                setattr(self, name, None)

    def _drain(self, fd, stop):
        """Read and drop what Emacs paints on the terminal, so it never blocks on a full pty."""
        while not stop.is_set():
            try:
                if select.select([fd], [], [], 0.2)[0] and os.read(fd, 65536) == b"":
                    return
            except (OSError, ValueError):
                return

    def reset(self):
        self._stop()
        sock = os.path.join(self.base, "sock")
        shutil.rmtree(sock, ignore_errors=True)
        os.mkdir(sock, 0o700)
        self.sockpath = os.path.join(sock, "srv")
        init = os.path.join(self.base, "init.el")
        with open(init, "w") as f:
            read_only = "t" if self.read_only else "nil"
            f.write(INIT.replace("%(text)s", json.dumps(self.text)).replace("%(read_only)s", read_only))
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
        cmd = BWRAP + ["--bind", sock, "/sock", "--ro-bind", init, "/init.el",
                       "/usr/bin/emacs-gtk", "-Q", "-nw", "-l", "/init.el"]

        def ctty():
            """Emacs needs /dev/tty, so the pty is its controlling terminal. The tty turns C-g into SIGINT for the
            whole foreground group: bwrap ignores it (an ignored signal stays ignored across exec; Emacs installs
            its own handler) and only Emacs reacts."""
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)
            signal.signal(signal.SIGINT, signal.SIG_IGN)

        self.proc = subprocess.Popen(cmd, stdin=slave, stdout=slave, stderr=slave, close_fds=True, preexec_fn=ctty)
        self.master, self.slave = master, slave  # the slave stays open: its unread input says when Emacs took a key
        self.stop_drain = threading.Event()
        threading.Thread(target=self._drain, args=(master, self.stop_drain), daemon=True).start()
        self._wait_ready()
        self.emacs_pid = self._find_emacs()

    def _eval(self, expr):
        """Evaluate an expression in Emacs; the decoded JSON string it returns, or None if Emacs does not answer."""
        try:
            r = subprocess.run(["emacsclient", "-s", self.sockpath, "-e", expr], capture_output=True, text=True,
                               timeout=STEP_TIMEOUT)
        except subprocess.TimeoutExpired:
            return None
        if r.returncode != 0:
            return None
        return json.loads(json.loads(r.stdout.strip()))

    def _wait_ready(self):
        deadline = time.monotonic() + READY_TIMEOUT
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"emacs exited at startup with {self.proc.returncode}")
            if os.path.exists(self.sockpath):
                state = self._eval("(progn (message nil) (otchri-state))")
                if state is not None:
                    return state
            time.sleep(0.02)
        raise RuntimeError("emacs did not start")

    # ---- observation ---------------------------------------------------------------------------------------
    def _observe(self):
        """The state once Emacs has taken the key and two reads SETTLE seconds apart agree."""
        deadline = time.monotonic() + STEP_TIMEOUT
        while time.monotonic() < deadline and self.proc.poll() is None and unread(self.slave):
            time.sleep(0.001)
        time.sleep(QUIET)
        last = None
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                return {"alive": False, "exit": self.proc.returncode}
            state = self._eval("(otchri-state)")
            if state is not None:
                if last == state:
                    state["alive"] = True
                    return state
                last = state
            time.sleep(SETTLE)
        if self.proc.poll() is not None:
            return {"alive": False, "exit": self.proc.returncode}
        # A running Emacs that does not answer is a fault of this input mapper, not behaviour of Emacs: raise, so the
        # run is an error and no output symbol for it can reach the model.
        raise RuntimeError("emacs is running but does not answer its server socket")

    def _find_emacs(self):
        """Host pid of the Emacs process: a descendant of the bwrap we started (a second bwrap, the init of the
        sandbox's pid namespace, sits in between)."""
        parent, name = {}, {}
        for d in os.listdir("/proc"):
            if d.isdigit():
                try:
                    stat = Path(f"/proc/{d}/stat").read_text()
                except OSError:
                    continue
                name[int(d)] = stat[stat.index("(") + 1:stat.rindex(")")]
                parent[int(d)] = int(stat[stat.rindex(")") + 2:].split()[1])
        for pid, comm in name.items():
            if comm.startswith("emacs"):
                p = pid
                while p in parent and p != self.proc.pid:
                    p = parent[p]
                if p == self.proc.pid:
                    return pid
        raise RuntimeError("cannot find the emacs process under bwrap")

    def _idle(self):
        """Wait until Emacs sleeps and has used no CPU for a few samples in a row: it is back in its command loop,
        not finishing the previous `emacsclient` request."""
        deadline = time.monotonic() + IDLE_TIMEOUT
        previous, stable = None, 0
        while time.monotonic() < deadline:
            try:
                stat = Path(f"/proc/{self.emacs_pid}/stat").read_text()
                state = stat[stat.rindex(")") + 2:].split()[0]
                ran = Path(f"/proc/{self.emacs_pid}/schedstat").read_text().split()[0]
            except OSError:  # Emacs is gone
                return
            stable = stable + 1 if (state == "S" and ran == previous) else 0
            if stable >= IDLE_SAMPLES:
                return
            previous = ran
            time.sleep(0.002)
        raise RuntimeError("emacs is not idle")

    def _press(self, data):
        """Write one key and observe. C-g is the one key that does not wait in the input queue: the tty turns it into
        SIGINT, which quits whatever Emacs is running. `emacsclient` has its answer and exits before Emacs is done
        with the request, so a C-g written right after it can quit the request: Emacs then says `Quit emacsclient
        request` and the key has no other effect, or, less often, Emacs stops answering its socket for good. Hence
        the key is written only once Emacs is idle (`_idle`). If the message shows up anyway, the same key is sent
        again, which is what a single C-g would have done."""
        for _ in range(RESENDS):
            if self.proc.poll() is not None:
                return {"alive": False, "exit": self.proc.returncode}
            self._idle()
            os.write(self.master, data)
            state = self._observe()
            if state.get("msg") != "Quit emacsclient request":
                return state
        return state

    # ---- inputs: one key each ------------------------------------------------------------------------------
    @action(doc="C-x, the prefix key of the global ctl-x-map")
    def c_x(self):
        return self._press(b"\x18")

    @action(doc="C-c, the prefix key for mode-specific commands (nothing is bound under it in fundamental mode)")
    def c_c(self):
        return self._press(b"\x03")

    @action(doc="C-g, keyboard-quit")
    def c_g(self):
        return self._press(b"\x07")

    @action(doc="C-s, forward incremental search")
    def c_s(self):
        return self._press(b"\x13")

    @action(doc="C-r, backward incremental search")
    def c_r(self):
        return self._press(b"\x12")

    @action(doc="RET")
    def ret(self):
        return self._press(b"\r")

    @action(doc="the key a")
    def key_a(self):
        return self._press(b"a")

    @action(doc="the key b")
    def key_b(self):
        return self._press(b"b")

    @action(doc="the key h (C-x h is mark-whole-buffer)")
    def key_h(self):
        return self._press(b"h")
