"""Server side of the adapter worker: starts it, talks to it, and kills it when it hangs."""

from __future__ import annotations

import json
import queue
import subprocess
import sys
import threading
from pathlib import Path
from typing import IO, Any


class AdapterError(RuntimeError):
    """The adapter's own code raised. ``traceback`` is the worker-side traceback."""

    def __init__(self, message: str, traceback: str = ""):
        super().__init__(message)
        self.traceback = traceback


class AdapterTimeout(RuntimeError):
    """The worker did not answer in time; it was killed and will be restarted on the next call."""


class AdapterHost:
    def __init__(self, path: Path, config: dict[str, Any], log_path: Path, *,
                 step_timeout: float = 30.0, reset_timeout: float = 60.0, worker: int = 0):
        self.path = Path(path)
        self.config = config
        self.worker = worker
        self.log_path = Path(log_path)
        self.step_timeout = step_timeout
        self.reset_timeout = reset_timeout
        self._proc: subprocess.Popen | None = None
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._log: IO[str] | None = None
        self.info: dict[str, Any] = {}

    # -- lifecycle ---------------------------------------------------------------------------------------------
    def start(self) -> dict[str, Any]:
        self.close()
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log = open(self.log_path, "a", buffering=1)  # noqa: SIM115 - lives as long as the worker
        self._proc = subprocess.Popen(
            [sys.executable, "-m", "otchri.adapter.worker"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._log, text=True, bufsize=1,
        )
        self._lines = queue.Queue()
        threading.Thread(target=self._pump, args=(self._proc.stdout, self._lines), daemon=True).start()
        self.info = self._call(self._load_request(), self.reset_timeout)
        return self.info

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            try:
                proc.stdin.write(json.dumps({"op": "shutdown"}) + "\n")
                proc.stdin.flush()
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                proc.kill()
                proc.wait()
        if self._log is not None:
            self._log.close()
            self._log = None

    # -- operations --------------------------------------------------------------------------------------------
    def reset(self) -> None:
        self._call({"op": "reset"}, self.reset_timeout)

    def step(self, name: str, params: dict[str, str] | None = None) -> Any:
        req: dict[str, Any] = {"op": "step", "input": name}
        if params:
            req["params"] = params
        return self._call(req, self.step_timeout)

    # -- internals ---------------------------------------------------------------------------------------------
    @staticmethod
    def _pump(stream: IO[str], lines: queue.Queue) -> None:
        for line in stream:
            lines.put(line)
        lines.put(None)  # worker exited

    def _call(self, req: dict[str, Any], timeout: float) -> Any:
        if self._proc is None or self._proc.poll() is not None:
            if not self._may_restart(req["op"]):
                raise AdapterError("adapter worker is not running (killed after a failure); the run must restart "
                                   "from reset")
            self.start()
        try:
            self._proc.stdin.write(json.dumps(req) + "\n")
            self._proc.stdin.flush()
            line = self._lines.get(timeout=timeout)
        except queue.Empty:
            self._kill()
            raise AdapterTimeout(f"adapter did not answer {req['op']!r} within {timeout}s; worker restarted") from None
        except OSError as exc:
            self._kill()
            raise AdapterError(f"adapter worker died: {exc}; see {self.log_path}") from exc
        if line is None:
            self._kill()
            raise AdapterError(f"adapter worker exited during {req['op']!r}; see {self.log_path}")
        resp = json.loads(line)
        if not resp["ok"]:
            raise AdapterError(resp["error"], resp.get("traceback", ""))
        return resp["result"]

    def _load_request(self) -> dict[str, Any]:
        return {"op": "load", "path": str(self.path), "config": self.config, "worker": self.worker}

    def _may_restart(self, op: str) -> bool:
        # only a reset may bring a dead adapter back: a step on a fresh worker would run from an unknown state
        return op == "reset"

    def _kill(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait()


class MapperHost(AdapterHost):
    """Worker hosting an agent-written mapper ``abstract(raw) -> str``. Stateless, so it may restart any time."""

    BATCH = 500

    def __init__(self, path: Path, log_path: Path, *, timeout: float = 30.0):
        super().__init__(path, {}, log_path, step_timeout=timeout, reset_timeout=timeout)
        self._map_lock = threading.Lock()  # parallel learning workers share one mapper

    @property
    def terminal(self) -> frozenset[str]:
        """Output symbols the mapper declares absorbing (its TERMINAL)."""
        return frozenset(self.info.get("terminal", ()))

    def _load_request(self) -> dict[str, Any]:
        return {"op": "load_mapper", "path": str(self.path)}

    def _may_restart(self, op: str) -> bool:
        return op != "load_mapper"

    def map(self, raws: list[Any]) -> list[str]:
        out: list[str] = []
        with self._map_lock:
            for i in range(0, len(raws), self.BATCH):
                out += self._call({"op": "map", "raws": raws[i:i + self.BATCH]}, self.step_timeout)
        return out
