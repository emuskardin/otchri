"""A reference for the run-time-error experiment, in plain Python, no Redis: one connection, key `a` that is absent, a
string or a set. It returns the same raw replies as redis_adapter.py, so the same mapper applies.

Rules as read from the documentation and the source:
- SET a 1 makes a string, whatever the key was. DEL removes it (1 if it was there, else 0). GET answers the value, nil
  for an absent key, and WRONGTYPE for a set. SADD a 1 makes an absent key a set (answers 1), answers 0 on a set (the
  member is there), and WRONGTYPE on a string.
- MULTI queues these commands (QUEUED) and does not look at the type when it queues. A nested MULTI is an error.
- `bad` (SET without arguments) is refused at once; inside MULTI it dooms the transaction.
- EXEC without MULTI is an error. EXEC of a doomed transaction answers EXECABORT and runs nothing. Otherwise EXEC runs
  the queue in order, each command on the data as the earlier ones left them; a command that fails (WRONGTYPE) puts an
  error in the answer array, and the rest still run: there is no rollback. Either way EXEC ends MULTI.
- DISCARD in MULTI drops the queue; without MULTI it is an error.
"""
from otchri.adapter import Adapter, action

OK = {"t": "simple", "v": "OK"}
QUEUED = {"t": "simple", "v": "QUEUED"}
WRONGTYPE = {"t": "error", "v": "WRONGTYPE Operation against a key holding the wrong kind of value"}


def err(text):
    return {"t": "error", "v": text}


class RedisRuntimeRef(Adapter):
    def reset(self):
        self.key = None  # None (absent), "str" or "set"
        self.queue = None  # None: not in MULTI
        self.doomed = False

    def _run(self, op):
        if op == "set":
            self.key = "str"
            return OK
        if op == "del":
            had = self.key is not None
            self.key = None
            return {"t": "int", "v": int(had)}
        if op == "get":
            if self.key == "set":
                return WRONGTYPE
            return {"t": "bulk", "v": "1"} if self.key == "str" else {"t": "nil"}
        if self.key == "str":  # sadd
            return WRONGTYPE
        added = self.key is None
        self.key = "set"
        return {"t": "int", "v": int(added)}

    def _cmd(self, op):
        if self.queue is not None:
            self.queue.append(op)
            return QUEUED
        return self._run(op)

    @action(doc="SET a 1")
    def set_a(self):
        return self._cmd("set")

    @action(doc="SADD a 1")
    def sadd_a(self):
        return self._cmd("sadd")

    @action(doc="GET a")
    def get_a(self):
        return self._cmd("get")

    @action(doc="DEL a")
    def del_a(self):
        return self._cmd("del")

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
        queue, doomed = self.queue, self.doomed
        self.queue, self.doomed = None, False
        if doomed:
            return err("EXECABORT Transaction discarded because of previous errors.")
        return {"t": "array", "v": [self._run(op) for op in queue]}

    @action(doc="DISCARD")
    def discard(self):
        if self.queue is None:
            return err("ERR DISCARD without MULTI")
        self.queue, self.doomed = None, False
        return OK

    @action(doc="SET without arguments")
    def bad(self):
        if self.queue is not None:
            self.doomed = True
        return err("ERR wrong number of arguments for 'set' command")
