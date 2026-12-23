"""A reference for the Redis experiment with two clients: the transaction rules as I read them in the Redis
documentation, in plain Python, with no Redis and no container. It returns the same raw replies as redis_adapter.py,
so the same mapper applies, and its model can be compared with the learned one.

The rules: data is one key `a` (present or not). The first connection can be in MULTI, which queues SET and GET
(`+QUEUED`) and refuses a nested MULTI, WATCH, and nothing else here. WATCH marks the key watched; a write that
changes the key from either connection while it is watched makes the watch dirty. DEL of a missing key changes
nothing. SET NX on a present key and SET XX on an absent key write nothing and answer nil, so they do not dirty a
watch; SET NX on an absent key and SET XX on a present key write and do. EXEC without MULTI and DISCARD without MULTI
are errors (and DISCARD does not unwatch then). EXEC runs the
queue, or answers a nil array when the watch is dirty; either way it ends MULTI and unwatches. DISCARD in MULTI drops
the queue and unwatches. A refused command (`bad`) dooms the transaction: EXEC then answers EXECABORT.

Connection resets: UNWATCH outside MULTI forgets the watch and the dirty flag and answers OK; inside MULTI it is
queued like any command, and at EXEC the dirty flag is checked first, so it cannot save a dirty transaction. RESET
(answers +RESET) runs at once even inside MULTI and does what DISCARD does, plus it answers +RESET also outside MULTI;
the data stay. FLUSHALL empties the database; it dirties a watch only if the watched key existed (like a DEL that
removes it); inside MULTI it is queued and runs at EXEC, in queue order.
"""
from otchri.adapter import Adapter, action

OK = {"t": "simple", "v": "OK"}
QUEUED = {"t": "simple", "v": "QUEUED"}


def err(text):
    return {"t": "error", "v": text}


class RedisRef(Adapter):
    def reset(self):
        self.db = False
        self.watching = False
        self.dirty = False
        self.queue = None  # None: not in MULTI
        self.doomed = False

    def _touch(self):
        if self.watching:
            self.dirty = True

    def _write(self):
        self.db = True
        self._touch()

    @action(doc="SET a 1")
    def set_a(self):
        if self.queue is not None:
            self.queue.append("set")
            return QUEUED
        self._write()
        return OK

    @action(doc="SET a 1 NX")
    def set_nx(self):
        if self.queue is not None:
            self.queue.append("nx")
            return QUEUED
        if self.db:
            return {"t": "nil"}
        self._write()
        return OK

    @action(doc="SET a 1 XX")
    def set_xx(self):
        if self.queue is not None:
            self.queue.append("xx")
            return QUEUED
        if not self.db:
            return {"t": "nil"}
        self._write()
        return OK

    @action(doc="GET a")
    def get_a(self):
        if self.queue is not None:
            self.queue.append("get")
            return QUEUED
        return {"t": "bulk", "v": "1"} if self.db else {"t": "nil"}

    @action(doc="DEL a")
    def del_a(self):
        if self.queue is not None:
            self.queue.append("del")
            return QUEUED
        if not self.db:
            return {"t": "int", "v": 0}
        self.db = False
        self._touch()
        return {"t": "int", "v": 1}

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

    def _end(self):
        self.queue = None
        self.doomed = False
        self.watching = False
        self.dirty = False

    @action(doc="EXEC")
    def exec(self):
        if self.queue is None:
            return err("ERR EXEC without MULTI")
        queue, doomed, dirty = self.queue, self.doomed, self.dirty
        self._end()
        if doomed:
            return err("EXECABORT Transaction discarded because of previous errors.")
        if dirty:
            return {"t": "nil_array"}
        out = []
        for op in queue:
            if op == "set":
                self.db = True
                out.append(OK)
            elif op == "get":
                out.append({"t": "bulk", "v": "1"} if self.db else {"t": "nil"})
            elif op == "nx":
                out.append({"t": "nil"} if self.db else OK)
                self.db = True
            elif op == "xx":
                out.append(OK if self.db else {"t": "nil"})
            elif op == "unwatch":
                out.append(OK)
            elif op == "flush":
                out.append(OK)
                self.db = False
            else:
                out.append({"t": "int", "v": int(self.db)})
                self.db = False
        return {"t": "array", "v": out}

    @action(doc="DISCARD")
    def discard(self):
        if self.queue is None:
            return err("ERR DISCARD without MULTI")
        self._end()
        return OK

    @action(doc="SET without arguments")
    def bad(self):
        if self.queue is not None:
            self.doomed = True
        return err("ERR wrong number of arguments for 'set' command")

    @action(doc="SET a 1 on the second connection")
    def other_set_a(self):
        self._write()
        return OK

    @action(doc="DEL a on the second connection")
    def other_del_a(self):
        if not self.db:
            return {"t": "int", "v": 0}
        self.db = False
        self._touch()
        return {"t": "int", "v": 1}

    @action(doc="UNWATCH")
    def unwatch(self):
        if self.queue is not None:
            self.queue.append("unwatch")
            return QUEUED
        self.watching = False
        self.dirty = False
        return OK

    @action(doc="RESET")
    def conn_reset(self):
        self._end()
        return {"t": "simple", "v": "RESET"}

    @action(doc="FLUSHALL")
    def flushall(self):
        if self.queue is not None:
            self.queue.append("flush")
            return QUEUED
        if self.db:
            self._touch()
        self.db = False
        return OK
