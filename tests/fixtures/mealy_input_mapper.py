"""Resettable transition table served by a real input mapper worker."""

from otchri.input_mapper import InputMapper, action


class TableInputMapper(InputMapper):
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
