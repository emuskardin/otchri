"""GIMP 2.10 (`gimp-console -i -b -`) driven through its Script-Fu batch interpreter, inside a bubblewrap sandbox.

Sandbox: no network, no host files (read-only /usr, a private tmpfs /tmp that is also HOME, /proc, /dev), empty
environment, killed with its parent. GIMP loads no data and no fonts (`-d -f`). Nothing is read or written outside
the sandbox, and no input opens or saves a file.

The feature is the selection of one image. Every input is one Script-Fu call on an image of SIZE x SIZE pixels
(default 8), and after it the input mapper reads the selection mask back (`gimp-selection-value` at every pixel) as
rows of `.` (not selected), `#` (fully selected) and `+` (partly selected, from feathering), and as the exact values
0 to 255 (`values`), so that an output mapper can choose how to group them.

A command is done when the interpreter has printed a marker that the input mapper sends after it, so no waiting window
stands in for time. `reset` does not restart GIMP (about 2 s): it deletes the image and makes a new one, whose
selection is empty; the input mapper checks that. GIMP is started again after a fault (no answer in STEP_TIMEOUT, or
the process died), and the fault is raised, so it never becomes an output symbol.

`feather` has a hidden counter: every application changes the values a little more (the value at a corner of a hole
rises by 1 each time, for 85 applications until nothing changes), and `sharpen` then cuts at 55, so the count decides
what `sharpen` gives for long words. Otchri stops such a run as `unbounded_state`. `max_feathers` bounds it in the
input mapper: after that many feathers since reset, `feather` does nothing and the output says `blocked`.

config: {"size": image side in pixels (default 8), "max_feathers": most feathers per run (default: no bound)}.
"""
import os
import re
import select
import subprocess
import time

from otchri.input_mapper import InputMapper, action

STEP_TIMEOUT = 20.0
START_TIMEOUT = 60.0
MARK = "@@END@@"
BWRAP = ["bwrap", "--unshare-all", "--die-with-parent", "--clearenv",
         "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
         "--symlink", "usr/bin", "/bin", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
         "--setenv", "HOME", "/tmp", "--setenv", "PATH", "/usr/bin", "--chdir", "/tmp"]
GIMP = ["/usr/bin/gimp-console", "-i", "-d", "-f", "-b", "-"]

PRELUDE = r"""
(define W %(size)d)
(define img 0)
(define (otchri-cell x y)
  (let ((v (car (gimp-selection-value img x y))))
    (cond ((= v 0) ".") ((= v 255) "#") (else "+"))))
(define (otchri-row y)
  (let loop ((x 0) (s ""))
    (if (= x W) s (loop (+ x 1) (string-append s (otchri-cell x y))))))
(define (otchri-mask)
  (let loop ((y 0) (s ""))
    (if (= y W) s (loop (+ y 1) (string-append s (if (= y 0) "" "/") (otchri-row y))))))
(define (otchri-vrow y)
  (let loop ((x 0) (s ""))
    (if (= x W) s
        (loop (+ x 1) (string-append s (if (= x 0) "" ",") (number->string (car (gimp-selection-value img x y))))))))
(define (otchri-values)
  (let loop ((y 0) (s ""))
    (if (= y W) s (loop (+ y 1) (string-append s (if (= y 0) "" "/") (otchri-vrow y))))))
(define (otchri-report)
  (display "@@STATE ") (display (otchri-mask)) (display " ") (display (otchri-values)) (display " @@") (newline))
(define (otchri-reset)
  (if (> img 0) (gimp-image-delete img))
  (set! img (car (gimp-image-new W W RGB)))
  (otchri-report))
"""


class Gimp(InputMapper):
    def setup(self):
        self.size = int(self.config.get("size", 8))
        self.max_feathers = self.config.get("max_feathers")
        self.feathers = 0
        self.proc = None
        self.buf = ""
        self._start()

    def teardown(self):
        self._kill()

    def _kill(self):
        if self.proc is not None:
            self.proc.kill()
            self.proc.wait()
            for f in (self.proc.stdin, self.proc.stdout):
                if f is not None and not f.closed:
                    f.close()
            self.proc = None

    def _start(self):
        self._kill()
        self.proc = subprocess.Popen(BWRAP + GIMP, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, bufsize=0)
        os.set_blocking(self.proc.stdout.fileno(), False)
        self.buf = ""
        self._send(PRELUDE % {"size": self.size}, START_TIMEOUT)

    def _send(self, code, timeout=STEP_TIMEOUT):
        """Send Script-Fu and return the output up to the marker that follows it."""
        data = (code.strip() + f'\n(begin (display "{MARK}") (newline))\n').encode()
        try:
            self.proc.stdin.write(data)
        except (BrokenPipeError, OSError):
            self._fault("gimp-console is gone")
        deadline = time.monotonic() + timeout
        while f"{MARK}\n" not in self.buf:
            left = deadline - time.monotonic()
            if left <= 0 or self.proc.poll() is not None:
                self._fault("gimp-console did not answer" if left <= 0 else "gimp-console exited")
            if select.select([self.proc.stdout], [], [], min(left, 0.5))[0]:
                chunk = os.read(self.proc.stdout.fileno(), 65536)
                if not chunk:
                    self._fault("gimp-console closed its output")
                self.buf += chunk.decode("utf-8", "replace")
        text, _, self.buf = self.buf.partition(f"{MARK}\n")
        return text

    def _fault(self, why):
        self._kill()
        raise RuntimeError(why)

    def _call(self, code):
        """Run one Script-Fu form and return the mask and anything GIMP printed that is not the REPL's own echo."""
        text = self._send(f"(begin {code} (otchri-report))")
        found = re.search(r"@@STATE (\S+) (\S+) @@", text)
        rest = re.sub(r"@@STATE \S+ \S+ @@", "", text)
        lines = [ln.strip() for ln in rest.replace("ts>", "\n").splitlines()]
        errors = [ln for ln in lines if re.search(r"error|warning|failed", ln, re.I)]
        if not found:
            self._fault(f"no selection mask in the reply: {text[-200:]!r}")
        values = [[int(v) for v in row.split(",")] for row in found.group(2).split("/")]
        return {"mask": found.group(1), "values": values, "error": errors[0] if errors else None}

    def reset(self):
        self.feathers = 0
        if self.proc is None or self.proc.poll() is not None:
            self._start()
        text = self._send("(otchri-reset)")
        found = re.search(r"@@STATE (\S+) (\S+) @@", text)
        if not found or set(found.group(1)) - {".", "/"}:
            self._fault(f"a new image does not start with an empty selection: {text[-200:]!r}")

    # ---- inputs: one Script-Fu call each ---------------------------------------------------------------------
    @action(doc="select the whole image")
    def all(self):
        return self._call("(gimp-selection-all img)")

    @action(doc="clear the selection")
    def none(self):
        return self._call("(gimp-selection-none img)")

    @action(doc="invert the selection (255 - value for every pixel)")
    def invert(self):
        return self._call("(gimp-selection-invert img)")

    @action(doc="replace the selection by the rectangle at (2, 2), 4 pixels wide and high")
    def rect(self):
        return self._call("(gimp-image-select-rectangle img CHANNEL-OP-REPLACE 2 2 4 4)")

    @action(doc="add the rectangle at (4, 4), 4 pixels wide and high, to the selection (CHANNEL-OP-ADD)")
    def rect_add(self):
        return self._call("(gimp-image-select-rectangle img CHANNEL-OP-ADD 4 4 4 4)")

    @action(doc="subtract the rectangle at (3, 1), 2 pixels wide and 5 high, from the selection (CHANNEL-OP-SUBTRACT)")
    def rect_sub(self):
        return self._call("(gimp-image-select-rectangle img CHANNEL-OP-SUBTRACT 3 1 2 5)")

    @action(doc="intersect the selection with the rectangle at (1, 1), 4 pixels wide and high (CHANNEL-OP-INTERSECT)")
    def rect_and(self):
        return self._call("(gimp-image-select-rectangle img CHANNEL-OP-INTERSECT 1 1 4 4)")

    @action(doc="feather the selection by 1 pixel (gimp-selection-feather): a Gaussian blur of the selection mask")
    def feather(self):
        if self.max_feathers is not None and self.feathers >= self.max_feathers:
            return {**self._call("(begin)"), "blocked": True}
        self.feathers += 1
        return self._call("(gimp-selection-feather img 1)")

    @action(doc="replace the selection by its border, 1 pixel (gimp-selection-border)")
    def border(self):
        return self._call("(gimp-selection-border img 1)")

    @action(doc="sharpen the selection (gimp-selection-sharpen): documented as 'value > 127 becomes 255'; measured in "
               "2.10.38: 55 and above become 255, 54 and below become 0")
    def sharpen(self):
        return self._call("(gimp-selection-sharpen img)")

    @action(doc="grow the selection by 1 pixel on all sides")
    def grow(self):
        return self._call("(gimp-selection-grow img 1)")

    @action(doc="shrink the selection by 1 pixel on all sides")
    def shrink(self):
        return self._call("(gimp-selection-shrink img 1)")
