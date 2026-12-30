"""The additional input mapper workers of an experiment, used only when they do not influence each other."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from otchri.core.bounds import Bounds
from otchri.core.inputs import InputAbstraction
from otchri.core.project.project import Project
from otchri.input_mapper.host import InputMapperHost, WorkerError, WorkerTimeout
from otchri.learning.system import parallel


class WorkerPool:
    """Starts and stops the workers, and remembers per input mapper version whether they are independent."""

    def __init__(self, project: Project, params: dict[str, Any], experiment_id: str, bounds: Bounds | None):
        """Start without additional workers.

        :param project: Project with the input mapper.
        :param params: The experiment's options.
        :param experiment_id: The experiment, for the queries of the check.
        :param bounds: The experiment's bounds, if any.
        """
        self.project, self.params = project, params
        self.experiment_id, self.bounds = experiment_id, bounds
        self._extra: list[InputMapperHost] = []  # besides the project's own

    def start(self, n: int, abstraction: InputAbstraction, on_check: Callable[[], None],
              check_running: Callable[[], None]) -> tuple[list[InputMapperHost], dict[str, Any]]:
        """Start the workers, and check that they are independent, unless an earlier check showed it.

        :param n: Number of workers, with the project's own.
        :param abstraction: Input groups of the experiment.
        :param on_check: Called before a check that sends queries.
        :param check_running: Raises Stop when the experiment has to end.
        :return: The workers, or none when they are not independent, and the result of the check.
        """
        try:
            hosts = self.project.hosts.workers(n)
        except (WorkerError, WorkerTimeout) as exc:
            return [], {"ok": False, "workers": n, "error": f"starting the workers: {exc}",
                        "next": "Give each worker its own resources (self.worker), or use workers=1."}
        self._extra = hosts[1:]
        scope = self._scope(abstraction)
        known = self.project.store.get_meta("independence", {}).get(self.project.input_mapper_id)
        if known and known["ok"] and known["workers"] >= n and known.get("scope") == scope:
            return hosts, {**known, "checked": "earlier, for this input mapper version"}
        on_check()
        result = parallel.check(self.project, abstraction, hosts, self.params["alphabet"], self.params["walk_len"],
                                check_running, experiment_id=self.experiment_id, bounds=self.bounds)
        self.remember(result, abstraction)
        if not result["ok"]:
            self.stop()
            return [], result
        return hosts, result

    def stop(self) -> None:
        """Close the additional workers.

        :return: None.
        """
        for host in self._extra:
            host.close()
        self._extra = []

    def remember(self, result: dict[str, Any], abstraction: InputAbstraction) -> None:
        """Save whether the workers are independent, for the input mapper version and learning settings.

        :param result: Result of the check, or of a conflict during learning.
        :param abstraction: Input groups of the experiment.
        :return: None.
        """
        record = {k: result[k] for k in ("ok", "workers") if k in result}
        record.update(scope=self._scope(abstraction), t=time.time())
        known = self.project.store.get_meta("independence", {})
        self.project.store.set_meta("independence", known | {self.params["input_mapper_id"]: record})

    def _scope(self, abstraction: InputAbstraction) -> dict[str, Any]:
        """:return: The settings that a saved result holds for."""
        scope = {"output_mapper": self.params["output_mapper_id"], "alphabet": sorted(self.params["alphabet"]),
                 "partition": abstraction.partition, "walk_len": self.params["walk_len"]}
        if self.bounds:
            scope["bounds"] = self.bounds.specs
        return scope
