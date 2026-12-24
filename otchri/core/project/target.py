"""Who may use a project directory, and who may use the target."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path


class ProjectBusy(RuntimeError):
    """The project directory already has an active owner."""


def claim_directory(root: Path) -> sqlite3.Connection:
    """Hold a process-wide writer lock on a database separate from trace storage.

    :param root: Project directory.
    :return: Connection that owns the directory until closed.
    """
    lock = sqlite3.connect(root / ".otchri.lock", timeout=0, check_same_thread=False)
    try:
        lock.execute("BEGIN IMMEDIATE")
    except sqlite3.Error as exc:
        lock.close()
        if exc.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise ProjectBusy(f"project {root.resolve()} is already open in another Otchri instance") from exc
        raise
    return lock


class TargetLease:
    """Lets one caller at a time use the target. An experiment or a batch can reserve it for as long as it runs."""

    def __init__(self):
        """Start without an owner."""
        self.lock = threading.Condition(threading.RLock())
        self._owner: tuple[str, Callable[[], None]] | None = None
        self._thread: int | None = None  # the thread that uses the target now
        self._closing = False

    @contextmanager
    def access(self, owner: str | None = None):
        """Hold exclusive synchronous access while respecting experiment and batch ownership.

        :param owner: ID of the experiment or batch requesting access, if any.
        :return: A context manager that yields ``None`` once access is granted.
        """
        with self.lock:
            current = threading.get_ident()
            previous = self._thread
            if previous != current:
                if self._closing:
                    raise ValueError("project is closing")
                if self._owner is not None and self._owner[0] != owner:
                    raise ValueError(f"learning {self._owner[0]} is running and owns the target; "
                                     "wait or stop_experiment")
            self._thread = current
            try:
                yield
            finally:
                self._thread = previous

    def claim(self, owner: str, stop: Callable[[], None]) -> None:
        """Reserve the target until an experiment or batch releases it.

        :param owner: ID that will own the target.
        :param stop: Callback that requests the experiment or batch to stop.
        :return: None.
        """
        with self.access():
            if self._owner is not None:
                raise ValueError(f"learning {self._owner[0]} is running and owns the target; wait or stop_experiment")
            self._owner = (owner, stop)

    def release(self, owner: str) -> None:
        """Release the reservation if it belongs to the supplied owner.

        :param owner: Current owner ID.
        :return: None.
        """
        with self.lock:
            if self._owner is not None and self._owner[0] == owner:
                self._owner = None
                self.lock.notify_all()

    def close(self) -> None:
        """Stop the owner, wait until it has released the target, and let nobody else in.

        :return: None.
        """
        with self.lock:
            self._closing = True
            if self._owner is not None:
                self._owner[1]()
                self.lock.wait_for(lambda: self._owner is None)
