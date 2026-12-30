"""The worker processes of a project: its input mapper, its output mapper, and saved versions of both when they are
needed."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

from otchri.core.project.current import (
    current_input_mapper,
    current_output_mapper,
    require_input_mapper,
    require_output_mapper,
)
from otchri.core.store import TraceStore
from otchri.input_mapper.host import InputMapperHost, OutputMapperHost


class Hosts:
    """Starts the workers on demand, from the sources saved in the project, and stops them."""

    def __init__(self, root: Path, store: TraceStore, lock: threading.RLock, step_timeout: float,
                 reset_timeout: float):
        """Start without a worker.

        :param root: Project directory.
        :param store: Project trace store, with the sources.
        :param lock: The project's lock on versions, workers and views.
        :param step_timeout: Per-step and output mapper call timeout in seconds.
        :param reset_timeout: Reset and input mapper setup timeout in seconds.
        """
        self.root, self.store = root, store
        self.step_timeout, self.reset_timeout = step_timeout, reset_timeout
        self._lock = lock
        self._input_mapper: InputMapperHost | None = None
        self._output_mapper: OutputMapperHost | None = None
        self._other: tuple[str, InputMapperHost] | None = (
            None  # the saved input mapper version that input_mapper_for runs
        )

    # -- the current versions ------------------------------------------------------------------------------------
    def input_mapper(self) -> InputMapperHost:
        """:return: The current input mapper's worker, started when it does not run."""
        with self._lock:
            if self._input_mapper is None:
                aid = require_input_mapper(self.store)
                config = self.store.input_mapper(aid)["config"]
                host = self._new_input_mapper(self.input_mapper_path(aid), config)
                host.start()
                self._input_mapper = host
            return self._input_mapper

    def stop_input_mapper(self) -> None:
        """Stop the current input mapper's worker. The next use of the current input mapper starts one again.

        :return: None.
        """
        with self._lock:
            if self._input_mapper is not None:
                self._input_mapper.close()
                self._input_mapper = None

    def output_mapper(self) -> OutputMapperHost:
        """:return: The current output mapper's worker, started when it does not run."""
        with self._lock:
            if self._output_mapper is None:
                mid = require_output_mapper(self.store)
                path = self._snapshot_path("output_mappers", mid)
                host = self._new_output_mapper(path)
                host.start()
                self._output_mapper = host
            return self._output_mapper

    def switch_input_mapper(self, aid: str, source: str, config: dict[str, Any]) -> dict[str, Any]:
        """Save the source of an input mapper version and run it instead of the current one.

        :param aid: Input mapper version.
        :param source: Its source.
        :param config: Its configuration.
        :return: What the worker says about it. When it does not start, the current one goes on.
        """
        with self._lock:
            host = self._new_input_mapper(self._write("input_mappers", aid, source), config)
            info = host.start()
            if self._input_mapper is not None:
                self._input_mapper.close()
            self._input_mapper = host
            return info

    def new_output_mapper(self, mid: str, source: str) -> OutputMapperHost:
        """Save the source of an output mapper version and start it, next to the current one.

        :param mid: Output mapper version.
        :param source: Its source.
        :return: Its worker, for ``switch_output_mapper``.
        """
        host = self._new_output_mapper(self._write("output_mappers", mid, source))
        host.start()
        return host

    def switch_output_mapper(self, host: OutputMapperHost) -> None:
        """Use an output mapper worker instead of the current one, which stops.

        :param host: The new worker.
        :return: None.
        """
        with self._lock:
            previous, self._output_mapper = self._output_mapper, host
            if previous is not None:
                previous.close()

    # -- other versions and workers ------------------------------------------------------------------------------
    @contextmanager
    def output_mapper_for(self, mid: str) -> Iterator[OutputMapperHost]:
        """Use a saved output mapper without switching the project's active abstraction."""
        source = self.store.output_mapper_source(mid)
        if source is None:
            raise ValueError(f"no output mapper {mid} in this project")
        path = self._snapshot("output_mappers", mid, source)
        if mid == current_output_mapper(self.store):
            yield self.output_mapper()
            return
        host = self._new_output_mapper(path)
        try:
            host.start()
            yield host
        finally:
            host.close()

    @contextmanager
    def input_mapper_for(self, aid: str) -> Iterator[InputMapperHost | None]:
        """Use a saved input mapper version without switching the project's active one. The active one stops first,
        so that
        the two never share the target, and starts again on its next use. Queries on ``aid`` made inside share its
        worker.

        :param aid: Input mapper version.
        :return: Its host, or None for the active version, whose host the project manages.
        """
        if aid == current_input_mapper(self.store):
            yield None
            return
        if self._other is not None and self._other[0] == aid:
            yield self._other[1]
            return
        meta = self.store.input_mapper(aid)
        if meta is None:
            raise ValueError(f"no input mapper {aid}: project_summary(section='input_mappers') shows the versions")
        path = self._snapshot("input_mappers", aid, meta["source"])
        self.stop_input_mapper()
        host = self._new_input_mapper(path, meta["config"])
        self._other = (aid, host)
        try:
            host.start()
            yield host
        finally:
            self._other = None
            host.close()

    def workers(self, n: int) -> list[InputMapperHost]:
        """Start additional hosts for the current input mapper.

        :param n: Total number of workers, including the one of ``input_mapper``.
        :return: The current input mapper's worker followed by caller-owned hosts.
        """
        aid = require_input_mapper(self.store)
        config = self.store.input_mapper(aid)["config"]
        hosts = [self.input_mapper()]
        try:
            for i in range(1, n):
                hosts.append(self._new_input_mapper(self.input_mapper_path(aid), config, worker=i))
                hosts[-1].start()
        except Exception:
            for h in hosts[1:]:
                h.close()
            raise
        return hosts

    def close(self) -> None:
        """Stop the current workers.

        :return: None.
        """
        with self._lock, ExitStack() as cleanup:
            for host in (self._input_mapper, self._output_mapper):
                if host is not None:
                    cleanup.callback(host.close)
            self._input_mapper = self._output_mapper = None

    def input_mapper_path(self, aid: str) -> Path:
        """Locate the source snapshot of a saved input mapper.

        :param aid: Input mapper version ID.
        :return: Path to its snapshot.
        """
        return self._snapshot_path("input_mappers", aid)

    # -- internals -----------------------------------------------------------------------------------------------
    def _snapshot_path(self, folder: str, version: str) -> Path:
        """Use an existing snapshot at the path it was saved under.

        :param folder: Snapshot directory under the current naming convention.
        :param version: Version ID.
        :return: The existing snapshot path or where a new snapshot goes.
        """
        path = self.root / folder / f"{version}.py"
        if not path.is_file():
            earlier_folder = {"input_mappers": "adapters", "output_mappers": "mappers"}[folder]
            earlier_path = self.root / earlier_folder / path.name
            if earlier_path.is_file():
                return earlier_path
        return path

    def _snapshot(self, folder: str, version: str, source: str) -> Path:
        """The file of a saved input mapper or output mapper version, written again when it is missing.

        :param folder: ``input_mappers`` or ``output_mappers``.
        :param version: Version ID, a hash of the source.
        :param source: The source saved in the project.
        :return: Its path. Raises ValueError when the file was changed.
        """
        path = self._snapshot_path(folder, version)
        if not path.is_file():
            path.parent.mkdir(exist_ok=True)
            path.write_text(source)
        elif path.read_text() != source:
            raise ValueError(f"{path} was changed: it must stay the source saved for {version}")
        return path

    def _write(self, folder: str, version: str, source: str) -> Path:
        """Write the file of a version that is loaded now.

        :param folder: ``input_mappers`` or ``output_mappers``.
        :param version: Version ID, a hash of the source.
        :param source: The source.
        :return: Its path.
        """
        path = self._snapshot_path(folder, version)
        path.parent.mkdir(exist_ok=True)
        path.write_text(source)
        return path

    def _new_output_mapper(self, path: Path) -> OutputMapperHost:
        """:return: A worker for an output mapper file, not started."""
        return OutputMapperHost(path, self.root / "logs" / "output_mapper.log", timeout=self.step_timeout)

    def _new_input_mapper(self, path: Path, config: dict[str, Any], worker: int = 0) -> InputMapperHost:
        """Configure an input mapper subprocess for a worker slot.

        :param path: Path to the snapshotted input mapper source.
        :param config: Configuration to send to the input mapper.
        :param worker: Worker index used for configuration and logging.
        :return: The configured input mapper host before startup.
        """
        log_name = f"input_mapper.w{worker}.log" if worker else "input_mapper.log"
        return InputMapperHost(path, config, self.root / "logs" / log_name, step_timeout=self.step_timeout,
                           reset_timeout=self.reset_timeout, worker=worker)
