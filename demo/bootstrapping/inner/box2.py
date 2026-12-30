"""Revision. The inner target: a box that holds one thing. Files in config["dir"] switch its behaviour while it runs."""
import os
import time
from pathlib import Path

from otchri.input_mapper import InputMapper, action


class Box(InputMapper):
    WRONG = False  # boxb.py: another implementation

    def on(self, name):
        return (Path(self.config["dir"]) / name).exists()

    def gate(self):
        end = time.monotonic() + 20
        if self.on("gate"):
            (Path(self.config["dir"]) / "held").touch()
        while self.on("gate") and time.monotonic() < end:
            time.sleep(0.01)
        if self.on("raise"):
            raise RuntimeError("the target is down")
        if self.on("die"):
            os._exit(3)

    def reset(self):
        self.full = False

    @action()
    def fill(self):
        self.gate()
        if self.full:
            return "full"
        self.full = True
        return "ok"

    @action()
    def take(self):
        self.gate()
        if not self.full:
            return "taken" if self.on("buggy") else ("gone" if self.WRONG else "empty")
        self.full = False
        return "taken"

    @action(params={"size": {"small": 1, "medium": 2, "large": 9}})
    def put(self, size):
        self.gate()
        if not isinstance(size, int) or size > 5:
            return "too large"
        return self.fill()
