"""Start and communicate with the workers for input and output mappers."""

from __future__ import annotations

import json
import queue
import subprocess
import sys
import threading
from pathlib import Path
from typing import IO, Any

INPUT_MAPPER_CODE = (
    "the input mapper's own code raised "  # starts the message of a failure on a line of the input mapper file
)


class WorkerError(RuntimeError):
    """Worker communication or plugin execution failed."""

    def __init__(self, message: str, traceback: str = ""):
        """Store the worker failure and optional traceback.

        :param message: Failure summary.
        :param traceback: Formatted worker traceback.
        :return: None.
        """
        super().__init__(message)
        self.traceback = traceback


class WorkerTimeout(RuntimeError):
    """The worker missed its response deadline and was killed."""


class InputMapperHost:
    _plugin_name = "input mapper"

    def __init__(self, path: Path, config: dict[str, Any], log_path: Path, *,
                 step_timeout: float = 30.0, reset_timeout: float = 60.0, worker: int = 0):
        """Configure a worker without starting it.

        :param path: Path to the plugin snapshot.
        :param config: Configuration for the input mapper instance.
        :param log_path: Destination for worker stderr.
        :param step_timeout: Response deadline for a step, in seconds.
        :param reset_timeout: Response deadline for loading or resetting, in seconds.
        :param worker: Zero-based worker index.
        :return: None.
        """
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
        """Start a fresh process and load the configured plugin.

        :return: Metadata reported by the loaded plugin.
        """
        self.close()
        self.info = {}
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log = open(self.log_path, "a", buffering=1)  # noqa: SIM115 - lives as long as the worker
        try:
            self._proc = subprocess.Popen(
                [sys.executable, "-m", "otchri.input_mapper.worker"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._log, text=True, bufsize=1,
            )
            self._lines = queue.Queue()
            threading.Thread(target=self._pump, args=(self._proc.stdout, self._lines), daemon=True).start()
            self.info = self._call(self._load_request(), self.reset_timeout)
        except BaseException:
            self.close()
            raise
        return self.info

    def close(self) -> None:
        """Try graceful shutdown, then kill the worker if needed and close its log.

        :return: None.
        """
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
        """Reset the target, restarting an unavailable worker first.

        :return: None.
        """
        self._call({"op": "reset"}, self.reset_timeout)

    def step(self, name: str, params: dict[str, str] | None = None, values: dict[str, Any] | None = None) -> Any:
        """Execute one action on the current worker.

        :param name: Input mapper input name.
        :param params: Selected value class for each action parameter.
        :param values: Concrete values to pass instead of their class's value, by parameter (fuzzing).
        :return: Raw observation returned by the input mapper.
        """
        req: dict[str, Any] = {"op": "step", "input": name}
        if params:
            req["params"] = params
        if values:
            req["values"] = values
        return self._call(req, self.step_timeout)

    def sample(self, name: str, param: str, cls: str) -> dict[str, Any]:
        """Draw one concrete value of a parameter class, calling its factory if it has one.

        :param name: Input mapper input name.
        :param param: Parameter of that input.
        :param cls: Class of that parameter.
        :return: ``{"value": ..., "fresh": bool}``; fresh classes give a new value on every draw.
        """
        return self._call({"op": "sample", "input": name, "param": param, "class": cls}, self.step_timeout)

    def reusable(self, traces: list[list[Any]], batch: int = 200) -> list[int]:
        """Ask the input mapper how many leading steps of each earlier trace it would answer the same.

        :param traces: Raw observations per trace.
        :param batch: Traces per request.
        :return: Reusable prefix length per trace.
        """
        out: list[int] = []
        for i in range(0, len(traces), batch):
            out += self._call({"op": "reusable", "traces": traces[i:i + batch]}, self.reset_timeout)
        return out

    # -- internals ---------------------------------------------------------------------------------------------
    @staticmethod
    def _pump(stream: IO[str], lines: queue.Queue) -> None:
        """Relay responses and signal end of stream with ``None``.

        :param stream: Worker stdout.
        :param lines: Queue of protocol lines.
        :return: None.
        """
        for line in stream:
            lines.put(line)
        lines.put(None)  # worker exited

    def _call(self, req: dict[str, Any], timeout: float) -> Any:
        """Send a request and await the next protocol response.

        :param req: JSON request including its operation name.
        :param timeout: Maximum wait for a response after writing, in seconds.
        :return: Decoded result from the worker.
        """
        if self._proc is None or self._proc.poll() is not None:
            if not self._may_restart(req["op"]):
                raise WorkerError(f"{self._plugin_name} worker is not running; the query must restart from reset")
            self.start()
        try:
            self._proc.stdin.write(json.dumps(req) + "\n")
            self._proc.stdin.flush()
            line = self._lines.get(timeout=timeout)
        except queue.Empty:
            self._kill()
            raise WorkerTimeout(
                f"{self._plugin_name} did not answer {req['op']!r} within {timeout}s; worker restarted"
            ) from None
        except OSError as exc:
            self._kill()
            raise WorkerError(f"{self._plugin_name} worker died: {exc}; see {self.log_path}") from exc
        if line is None:
            self._kill()
            raise WorkerError(f"{self._plugin_name} worker exited during {req['op']!r}; see {self.log_path}")
        resp = json.loads(line)
        if not resp["ok"]:
            raise WorkerError((INPUT_MAPPER_CODE if resp.get("input_mapper_code") else "") + resp["error"],
                               resp.get("traceback", ""))
        return resp["result"]

    def _load_request(self) -> dict[str, Any]:
        """Describe the input mapper to load in a fresh worker.

        :return: Load request with the snapshot, configuration, and worker index.
        """
        return {"op": "load", "path": str(self.path), "config": self.config, "worker": self.worker}

    def _may_restart(self, op: str) -> bool:
        """Allow automatic recovery at a query boundary.

        :param op: Pending operation name.
        :return: Whether the operation may start a fresh worker.
        """
        # only a reset may bring a dead input mapper back: a step on a fresh worker would run from an unknown state.
        # A sample draws a class value outside any query, and the query that uses it starts with a reset.
        return op in ("reset", "sample")

    def _kill(self) -> None:
        """Terminate a worker immediately and wait for it to exit.

        :return: None.
        """
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait()


class OutputMapperHost(InputMapperHost):
    """Worker hosting an agent-written output mapper ``abstract(raw) -> str``. Stateless, so it may restart any time."""

    BATCH = 500
    _plugin_name = "output mapper"

    def __init__(self, path: Path, log_path: Path, *, timeout: float = 30.0):
        """Configure a shared output mapper worker.

        :param path: Path to the output mapper snapshot.
        :param log_path: Destination for worker stderr.
        :param timeout: Response deadline for loading or mapping a batch, in seconds.
        :return: None.
        """
        super().__init__(path, {}, log_path, step_timeout=timeout, reset_timeout=timeout)
        self._map_lock = threading.Lock()  # parallel learning workers share one output mapper

    @property
    def terminal(self) -> frozenset[str]:
        """Read the output mapper's terminal declaration.

        :return: Absorbing symbols reported by the output mapper, or an empty set before loading.
        """
        return frozenset(self.info.get("terminal", ()))

    def _load_request(self) -> dict[str, Any]:
        """Describe the output mapper to load in a fresh worker.

        :return: Load request with the output mapper snapshot path.
        """
        return {"op": "load_output_mapper", "path": str(self.path)}

    def _may_restart(self, op: str) -> bool:
        """Allow output mapper operations to recover from a dead process.

        :param op: Pending operation name.
        :return: Whether the operation may start a fresh worker.
        """
        return op != "load_output_mapper"

    def map(self, raws: list[Any]) -> list[str]:
        """Map observations in batches on the shared worker.

        :param raws: Raw observations in trace order.
        :return: One abstract output per observation, in the same order.
        """
        out: list[str] = []
        with self._map_lock:
            for i in range(0, len(raws), self.BATCH):
                out += self._call({"op": "map", "raws": raws[i:i + self.BATCH]}, self.step_timeout)
        return out
