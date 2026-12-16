"""Resettable transition table served by a real adapter worker."""

from otchri.adapter import Adapter, action


class TableAdapter(Adapter):
    def setup(self):
        self.table = self.config["table"]

    def reset(self):
        self.state = self.config["initial"]

    def _step(self, letter):
        self.state, output = self.table[self.state][letter]
        return {"output": output}

    @action
    def left(self):
        return self._step("left")

    @action
    def right(self):
        return self._step("right")

    @action
    def read(self):
        return self._step("read")
