"""Redis 7 in a Docker container, driven over a unix socket: the transaction commands of one connection, and a
second connection that changes the data.

Container (one per adapter process, so one per Otchri worker): `redis:7-alpine`, no network (`--network none`),
read-only root file system, all capabilities dropped, no new privileges, 128 MB, 64 processes, the caller's uid, and
a hard life of LIFETIME seconds in case the adapter dies without removing it. Redis listens only on a unix socket in
a private temporary directory (mode 0700) that is mounted into the container; nothing else of the host is visible,
and nothing is published. Containers carry the label `otchri-experiment=redis`.

The adapter owns the container, as AGENTS.md asks: `setup` starts it, `reset` does not restart it (that would take
about a second) but opens a new connection and runs FLUSHALL, which clears the data and, because MULTI and WATCH
belong to the connection, the transaction state. A lost connection starts the container again; a container that does
not answer is a fault, raised and never an output symbol.

Inputs are single commands on key `a` with the constant value `1`: the data (SET, GET, DEL, and the conditional writes
`set_nx` = SET a 1 NX and `set_xx` = SET a 1 XX, which answer OK or nil) and the transaction state
(WATCH, MULTI, EXEC, DISCARD), all on the first connection. `other_set_a` and `other_del_a` are SET and DEL on a second
connection, the way another client changes a watched key; each action waits for its reply, so the order of the two
connections is fixed by the input word. Both connections are opened again at every `reset`. INCR and APPEND are left
out on purpose: their values grow, which is a counter.
Three inputs end or change state without a write of ours: `unwatch` (UNWATCH), `conn_reset` (the RESET command, which
puts the connection back to its start: it drops MULTI and the watches and keeps the data) and `flushall`
(FLUSHALL, which empties the database). They are separate from the adapter's own `reset`, which opens new connections.
`sadd_a` (SADD a 1) gives key `a` a second type: a set. It works on an absent key or a set and is refused on a string
(WRONGTYPE), and `get_a` is refused on a set. Inside MULTI Redis does not check types when it queues, so both answer
QUEUED and fail only at EXEC: that is a run-time error, which EXEC reports as an element of its array and which stops
nothing. The member is the constant `1`, so a set has one member: no growth.
`other_sadd_a` is the same SADD on the second connection: it is never queued, so it acts at once even while the first
connection is in MULTI.
`bad` is `SET` without arguments, which Redis refuses at once; inside MULTI that marks the transaction as failed.
Time is not used: no EXPIRE, no blocking command.

config: {"image": image name (default redis:7-alpine)}.
"""
import os
import shutil
import socket
import subprocess
import tempfile
import time
import uuid

from otchri.adapter import Adapter, action

IMAGE = "redis:7-alpine"
LABEL = "otchri-experiment=redis"
LIFETIME = 7200
START_TIMEOUT = 60.0
STEP_TIMEOUT = 10.0


class Resp:
    """The reply side of the Redis protocol (RESP2), over one socket."""

    def __init__(self, sock):
        self.sock = sock
        self.buf = b""

    def _fill(self):
        chunk = self.sock.recv(65536)
        if not chunk:
            raise ConnectionError("redis closed the connection")
        self.buf += chunk

    def _line(self):
        while b"\r\n" not in self.buf:
            self._fill()
        line, _, self.buf = self.buf.partition(b"\r\n")
        return line

    def command(self, *args):
        out = b"*%d\r\n" % len(args)
        for a in args:
            b = a.encode()
            out += b"$%d\r\n%s\r\n" % (len(b), b)
        self.sock.sendall(out)
        return self.read()

    def read(self):
        line = self._line()
        kind, rest = line[:1], line[1:]
        if kind == b"+":
            return {"t": "simple", "v": rest.decode()}
        if kind == b"-":
            return {"t": "error", "v": rest.decode()}
        if kind == b":":
            return {"t": "int", "v": int(rest)}
        if kind == b"$":
            n = int(rest)
            if n < 0:
                return {"t": "nil"}
            while len(self.buf) < n + 2:
                self._fill()
            data, self.buf = self.buf[:n], self.buf[n + 2:]
            return {"t": "bulk", "v": data.decode("utf-8", "replace")}
        if kind == b"*":
            n = int(rest)
            if n < 0:
                return {"t": "nil_array"}
            return {"t": "array", "v": [self.read() for _ in range(n)]}
        raise ConnectionError(f"not a RESP reply: {line[:60]!r}")


class RedisDocker(Adapter):
    def setup(self):
        self.image = self.config.get("image", IMAGE)
        self.name = f"otchri-redis-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self.dir = tempfile.mkdtemp(prefix="otchri-redis-")
        self.sock_path = os.path.join(self.dir, "r.sock")
        self.conn = None
        self.other = None
        self._start_container()

    def teardown(self):
        self._close()
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True, timeout=60)
        shutil.rmtree(self.dir, ignore_errors=True)

    # ---- the container ---------------------------------------------------------------------------------------
    def _start_container(self):
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True, timeout=60)
        if os.path.exists(self.sock_path):
            os.unlink(self.sock_path)
        run = subprocess.run(
            ["docker", "run", "-d", "--name", self.name, "--label", LABEL,
             "--network", "none", "--read-only", "--tmpfs", "/data:rw,size=8m",
             "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
             "--pids-limit", "64", "--memory", "128m", "--cpus", "1",
             "--user", f"{os.getuid()}:{os.getgid()}", "--log-opt", "max-size=1m",
             "-v", f"{self.dir}:/sock", "--entrypoint", "sh", self.image, "-c",
             f'exec timeout {LIFETIME} redis-server --port 0 --unixsocket /sock/r.sock --save "" --appendonly no'],
            capture_output=True, text=True, timeout=START_TIMEOUT)
        if run.returncode != 0:
            raise RuntimeError(f"docker run failed: {run.stderr.strip()[-300:]}")
        deadline = time.monotonic() + START_TIMEOUT
        while True:
            try:
                self._connect()
                if self.conn.command("PING") == {"t": "simple", "v": "PONG"}:
                    return
            except OSError:
                self._close()
            if time.monotonic() > deadline:
                raise RuntimeError("redis did not answer PING after the container started")
            time.sleep(0.05)

    def _open(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(STEP_TIMEOUT)
        try:
            s.connect(self.sock_path)
        except OSError:
            s.close()
            raise
        return Resp(s)

    def _connect(self):
        self._close()
        self.conn = self._open()
        self.other = self._open()

    def _close(self):
        for c in (self.conn, self.other):
            if c is not None:
                c.sock.close()
        self.conn = self.other = None

    def _running(self):
        out = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", self.name],
                             capture_output=True, text=True, timeout=30)
        return out.stdout.strip() == "true"

    def reset(self):
        try:
            self._connect()
            ok = self.conn.command("FLUSHALL")
        except OSError as err:
            if self._running():
                raise RuntimeError("redis is running but does not answer on its socket") from err
            self._start_container()
            ok = self.conn.command("FLUSHALL")
        if ok != {"t": "simple", "v": "OK"} or self.conn.command("DBSIZE") != {"t": "int", "v": 0}:
            raise RuntimeError(f"a new connection does not start with an empty database: FLUSHALL gave {ok}")
        if self.other.command("PING") != {"t": "simple", "v": "PONG"}:
            raise RuntimeError("the second connection does not answer PING")

    def _do(self, *args, second=False):
        try:
            return (self.other if second else self.conn).command(*args)
        except OSError as e:
            self._close()
            raise RuntimeError(f"redis did not answer {args[0]}: {e}") from e

    # ---- inputs: one command each ----------------------------------------------------------------------------
    @action(doc="SET a 1")
    def set_a(self):
        return self._do("SET", "a", "1")

    @action(doc="GET a")
    def get_a(self):
        return self._do("GET", "a")

    @action(doc="DEL a")
    def del_a(self):
        return self._do("DEL", "a")

    @action(doc="WATCH a")
    def watch_a(self):
        return self._do("WATCH", "a")

    @action(doc="MULTI: start queueing commands")
    def multi(self):
        return self._do("MULTI")

    @action(doc="EXEC: run the queued commands, unless a watched key changed or a queued command was refused")
    def exec(self):
        return self._do("EXEC")

    @action(doc="DISCARD: drop the queue and unwatch")
    def discard(self):
        return self._do("DISCARD")

    @action(doc="SET with no arguments: refused at once with an arity error; inside MULTI it makes EXEC fail")
    def bad(self):
        return self._do("SET")

    @action(doc="SET a 1 on the second connection (another client); changes a key the first connection watches")
    def other_set_a(self):
        return self._do("SET", "a", "1", second=True)

    @action(doc="DEL a on the second connection (another client)")
    def other_del_a(self):
        return self._do("DEL", "a", second=True)

    @action(doc="SET a 1 NX: writes only if the key is absent; answers OK, or nil when it did nothing")
    def set_nx(self):
        return self._do("SET", "a", "1", "NX")

    @action(doc="SET a 1 XX: writes only if the key is present; answers OK, or nil when it did nothing")
    def set_xx(self):
        return self._do("SET", "a", "1", "XX")

    @action(doc="UNWATCH: forget the watched key and the dirty flag; inside MULTI it is only queued")
    def unwatch(self):
        return self._do("UNWATCH")

    @action(doc="RESET: put the connection back to its start (drops MULTI and the watches, keeps the data); "
                "answers +RESET")
    def conn_reset(self):
        return self._do("RESET")

    @action(doc="FLUSHALL: empty the database; inside MULTI it is queued and runs at EXEC")
    def flushall(self):
        return self._do("FLUSHALL")

    @action(doc="SADD a 1: adds to a set (an absent key becomes one); on a string it fails with WRONGTYPE, "
                "in MULTI only at EXEC")
    def sadd_a(self):
        return self._do("SADD", "a", "1")

    @action(doc="SADD a 1 on the second connection (another client): answers 1 when it creates the set, "
                "0 when the member is there, WRONGTYPE on a string")
    def other_sadd_a(self):
        return self._do("SADD", "a", "1", second=True)
