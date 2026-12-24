"""The worker processes of a project: its adapter, its mapper, and saved versions of both when they are needed."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

from otchri.adapter.host import AdapterHost, MapperHost
from otchri.core.project.current import current_adapter, current_mapper, require_adapter, require_mapper
from otchri.core.store import TraceStore


class Hosts:
    """Starts the workers on demand, from the sources saved in the project, and stops them."""

    def __init__(self, root: Path, store: TraceStore, lock: threading.RLock, step_timeout: float,
                 reset_timeout: float):
        """Start without a worker.

        :param root: Project directory.
        :param store: Project trace store, with the sources.
        :param lock: The project's lock on versions, workers and views.
        :param step_timeout: Per-step and mapper call timeout in seconds.
        :param reset_timeout: Reset and adapter setup timeout in seconds.
        """
        self.root, self.store = root, store
        self.step_timeout, self.reset_timeout = step_timeout, reset_timeout
        self._lock = lock
        self._adapter: AdapterHost | None = None
        self._mapper: MapperHost | None = None
        self._other: tuple[str, AdapterHost] | None = None  # the saved adapter version that adapter_for runs

    # -- the current versions ------------------------------------------------------------------------------------
    def adapter(self) -> AdapterHost:
        """:return: The current adapter's worker, started when it does not run."""
        with self._lock:
            if self._adapter is None:
                aid = require_adapter(self.store)
                host = self._new_adapter(self.root / "adapters" / f"{aid}.py", self.store.adapter(aid)["config"])
                host.start()
                self._adapter = host
            return self._adapter

    def stop_adapter(self) -> None:
        """Stop the current adapter's worker. The next use of the current adapter starts one again.

        :return: None.
        """
        with self._lock:
            if self._adapter is not None:
                self._adapter.close()
                self._adapter = None

    def mapper(self) -> MapperHost:
        """:return: The current mapper's worker, started when it does not run."""
        with self._lock:
            if self._mapper is None:
                host = self._new_mapper(self.root / "mappers" / f"{require_mapper(self.store)}.py")
                host.start()
                self._mapper = host
            return self._mapper

    def switch_adapter(self, aid: str, source: str, config: dict[str, Any]) -> dict[str, Any]:
        """Save the source of an adapter version and run it instead of the current one.

        :param aid: Adapter version.
        :param source: Its source.
        :param config: Its configuration.
        :return: What the worker says about it. When it does not start, the current one goes on.
        """
        with self._lock:
            host = self._new_adapter(self._write("adapters", aid, source), config)
            info = host.start()
            if self._adapter is not None:
                self._adapter.close()
            self._adapter = host
            return info

    def new_mapper(self, mid: str, source: str) -> MapperHost:
        """Save the source of a mapper version and start it, next to the current one.

        :param mid: Mapper version.
        :param source: Its source.
        :return: Its worker, for ``switch_mapper``.
        """
        host = self._new_mapper(self._write("mappers", mid, source))
        host.start()
        return host

    def switch_mapper(self, host: MapperHost) -> None:
        """Use a mapper worker instead of the current one, which stops.

        :param host: The new worker.
        :return: None.
        """
        with self._lock:
            previous, self._mapper = self._mapper, host
            if previous is not None:
                previous.close()

    # -- other versions and workers ------------------------------------------------------------------------------
    @contextmanager
    def mapper_for(self, mid: str) -> Iterator[MapperHost]:
        """Use a saved mapper without switching the project's active abstraction."""
        source = self.store.mapper_source(mid)
        if source is None:
            raise ValueError(f"no mapper {mid} in this project")
        path = self._snapshot("mappers", mid, source)
        if mid == current_mapper(self.store):
            yield self.mapper()
            return
        host = self._new_mapper(path)
        try:
            host.start()
            yield host
        finally:
            host.close()

    @contextmanager
    def adapter_for(self, aid: str) -> Iterator[AdapterHost | None]:
        """Use a saved adapter version without switching the project's active one. The active one stops first, so that
        the two never share the target, and starts again on its next use. Queries on ``aid`` made inside share its
        worker.

        :param aid: Adapter version.
        :return: Its host, or None for the active version, whose host the project manages.
        """
        if aid == current_adapter(self.store):
            yield None
            return
        if self._other is not None and self._other[0] == aid:
            yield self._other[1]
            return
        meta = self.store.adapter(aid)
        if meta is None:
            raise ValueError(f"no adapter {aid}: project_summary(section='adapters') shows the versions")
        path = self._snapshot("adapters", aid, meta["source"])
        self.stop_adapter()
        host = self._new_adapter(path, meta["config"])
        self._other = (aid, host)
        try:
            host.start()
            yield host
        finally:
            self._other = None
            host.close()

    def workers(self, n: int) -> list[AdapterHost]:
        """Start additional hosts for the current adapter.

        :param n: Total number of workers, including the one of ``adapter``.
        :return: The current adapter's worker followed by caller-owned hosts.
        """
        aid = require_adapter(self.store)
        config = self.store.adapter(aid)["config"]
        hosts = [self.adapter()]
        try:
            for i in range(1, n):
                hosts.append(self._new_adapter(self.root / "adapters" / f"{aid}.py", config, worker=i))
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
            for host in (self._adapter, self._mapper):
                if host is not None:
                    cleanup.callback(host.close)
            self._adapter = self._mapper = None

    # -- internals -----------------------------------------------------------------------------------------------
    def _snapshot(self, folder: str, version: str, source: str) -> Path:
        """The file of a saved adapter or mapper version, written again when it is missing.

        :param folder: ``adapters`` or ``mappers``.
        :param version: Version ID, a hash of the source.
        :param source: The source saved in the project.
        :return: Its path. Raises ValueError when the file was changed.
        """
        path = self.root / folder / f"{version}.py"
        if not path.is_file():
            path.parent.mkdir(exist_ok=True)
            path.write_text(source)
        elif path.read_text() != source:
            raise ValueError(f"{path} was changed: it must stay the source saved for {version}")
        return path

    def _write(self, folder: str, version: str, source: str) -> Path:
        """Write the file of a version that is loaded now.

        :param folder: ``adapters`` or ``mappers``.
        :param version: Version ID, a hash of the source.
        :param source: The source.
        :return: Its path.
        """
        path = self.root / folder / f"{version}.py"
        path.parent.mkdir(exist_ok=True)
        path.write_text(source)
        return path

    def _new_mapper(self, path: Path) -> MapperHost:
        """:return: A worker for a mapper file, not started."""
        return MapperHost(path, self.root / "logs" / "mapper.log", timeout=self.step_timeout)

    def _new_adapter(self, path: Path, config: dict[str, Any], worker: int = 0) -> AdapterHost:
        """Configure an adapter subprocess for a worker slot.

        :param path: Path to the snapshotted adapter source.
        :param config: Configuration to send to the adapter.
        :param worker: Worker index used for configuration and logging.
        :return: The configured adapter host before startup.
        """
        log_name = f"adapter.w{worker}.log" if worker else "adapter.log"
        return AdapterHost(path, config, self.root / "logs" / log_name, step_timeout=self.step_timeout,
                           reset_timeout=self.reset_timeout, worker=worker)
