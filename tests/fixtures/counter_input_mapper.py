"""Resettable increment/decrement target for learning and trace-reuse tests."""

from otchri.input_mapper import InputMapper, action


class Counter(InputMapper):
    """Expose success or failure, with optional raw depth and a configurable cap."""

    def setup(self):
        self.limit = self.config.get("limit")
        self.expose_count = self.config.get("expose_count", False)

    def reset(self):
        self.count = 0

    def _observation(self, ok):
        raw = {"ok": ok}
        if self.expose_count:
            raw["n"] = self.count
        return raw

    @action()
    def inc(self):
        if self.limit is not None and self.count >= self.limit:
            return self._observation(True) | {"taken": False}
        self.count += 1
        return self._observation(True)

    @action()
    def dec(self):
        if self.count == 0:
            return self._observation(False)
        self.count -= 1
        return self._observation(True)
