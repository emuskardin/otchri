"""A reference for the run with watch, a second client and a key with two types (string and set), in plain Python, no
Redis. It returns the same raw replies as redis_adapter.py, so the same mapper applies.

Rules as I read them. Key `a` is absent, a string or a set; the set has the one member 1.
- SET a 1 makes a string, whatever the key was, and counts as a modification. GET answers the value, nil for an absent
  key, WRONGTYPE for a set. SADD a 1 makes an absent key a set (answers 1, a modification), answers 0 on a set (the
  member is there: no modification), and WRONGTYPE on a string (no modification). DEL by the other client of an absent
  key answers 0 and modifies nothing.
- WATCH marks the key watched. A modification by either connection while it is watched makes the watch dirty. A repeated
  WATCH does not clean it. WATCH inside MULTI is an error.
- MULTI queues SET, SADD and GET (QUEUED) without looking at the type. Nested MULTI is an error.
- EXEC without MULTI is an error and does not end a watch. EXEC of a dirty watch answers a nil array and runs nothing.
  Otherwise it runs the queue in order on the key as it is then (the other client may have changed it since the commands
  were queued); a failing command puts an error in the array and the rest still run. Either way EXEC ends MULTI and
  the watch.
- The inputs `other_set_a`, `other_sadd_a` and `other_del_a` are the second connection; they are never queued. The
  second connection's SADD answers and modifies exactly as our own SADD does outside MULTI (1 and a modification on an
  absent key, 0 on a set, WRONGTYPE on a string).
"""
from otchri.adapter import Adapter, action

OK = {"t": "simple", "v": "OK"}
QUEUED = {"t": "simple", "v": "QUEUED"}
WRONGTYPE = {"t": "error", "v": "WRONGTYPE Operation against a key holding the wrong kind of value"}


def err(text):
    return {"t": "error", "v": text}


class RedisWatchTypesRef(Adapter):
    def reset(self):
        self.key = None  # None (absent), "str" or "set"
        self.watching = False
        self.dirty = False
        self.queue = None  # None: not in MULTI

    def _run(self, op):
        """Run one command on the data. Returns (reply, whether it modified the key)."""
        if op == "set":
            self.key = "str"
            return OK, True
        if op == "get":
            if self.key == "set":
                return WRONGTYPE, False
            return ({"t": "bulk", "v": "1"} if self.key == "str" else {"t": "nil"}), False
        if self.key == "str":  # sadd
            return WRONGTYPE, False
        if self.key == "set":
            return {"t": "int", "v": 0}, False
        self.key = "set"
        return {"t": "int", "v": 1}, True

    def _modified(self):
        if self.watching:
            self.dirty = True

    def _cmd(self, op):
        if self.queue is not None:
            self.queue.append(op)
            return QUEUED
        reply, modified = self._run(op)
        if modified:
            self._modified()
        return reply

    @action(doc="SET a 1")
    def set_a(self):
        return self._cmd("set")

    @action(doc="SADD a 1")
    def sadd_a(self):
        return self._cmd("sadd")

    @action(doc="GET a")
    def get_a(self):
        return self._cmd("get")

    @action(doc="WATCH a")
    def watch_a(self):
        if self.queue is not None:
            return err("ERR WATCH inside MULTI is not allowed")
        self.watching = True
        return OK

    @action(doc="MULTI")
    def multi(self):
        if self.queue is not None:
            return err("ERR MULTI calls can not be nested")
        self.queue = []
        return OK

    @action(doc="EXEC")
    def exec(self):
        if self.queue is None:
            return err("ERR EXEC without MULTI")
        queue, dirty = self.queue, self.dirty
        self.queue, self.watching, self.dirty = None, False, False
        if dirty:
            return {"t": "nil_array"}
        return {"t": "array", "v": [self._run(op)[0] for op in queue]}

    @action(doc="SET a 1 on the second connection")
    def other_set_a(self):
        self.key = "str"
        self._modified()
        return OK

    @action(doc="SADD a 1 on the second connection: runs at once, never queued")
    def other_sadd_a(self):
        reply, modified = self._run("sadd")
        if modified:
            self._modified()
        return reply

    @action(doc="DEL a on the second connection")
    def other_del_a(self):
        had = self.key is not None
        self.key = None
        if had:
            self._modified()
        return {"t": "int", "v": int(had)}
