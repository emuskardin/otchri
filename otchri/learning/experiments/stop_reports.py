"""Why an experiment ended early, for the agent that has to change the abstraction."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from otchri.analysis.confirming.observed import from_nondeterminism
from otchri.core.obstree import Conflict
from otchri.core.project.project import Project
from otchri.core.project.view import View
from otchri.learning.checks.pipeline import Stop
from otchri.learning.refinement import determinism
from otchri.learning.refinement.reports import conflict_report, terminal_report, unbounded_report, variety_report


def stop_report(project: Project, stop: Stop, read_view: Callable[[], View]) -> dict[str, Any]:
    """Explain a stop that is neither a conflict nor the time limit.

    :param project: The project.
    :param stop: Reason and evidence.
    :param read_view: Reads the stored evidence under the experiment's alphabet and bounds.
    :return: The report.
    """
    if stop.kind == "terminal_violation":
        return terminal_report(project, stop.detail)
    if stop.kind in ("output_variety", "state_budget"):
        return variety_report(read_view(), stop.kind, stop.detail, project.map_raws)
    if stop.kind == "unbounded_state":
        return unbounded_report(stop.detail)
    return {"kind": stop.kind, **stop.detail}


class ConflictDiagnosis:
    """Replays the conflict that ended an experiment, and reports what caused it."""

    def __init__(self, project: Project, experiment_id: str, params: dict[str, Any], check_running: Callable[[], None]):
        """Prepare for a conflict.

        :param project: The project.
        :param experiment_id: The experiment.
        :param params: Its options.
        :param check_running: Raises Stop when the experiment has to end.
        """
        self.project, self.experiment_id, self.params = project, experiment_id, params
        self.check_running = check_running
        self.unconfirmed = False  # a conflict with a parallel query whose replays did not finish

    def report(self, stop: Stop) -> dict[str, Any]:
        """Replay a conflict and explain it.

        :param stop: The conflict that ended learning.
        :return: Refinement report.
        """
        report = self._replayed(stop.conflict)
        if stop.detail.get("stored"):
            report["before_first_query"] = (
                f"The stored traces already had {stop.detail['stored']} conflict(s) under this output mapper and "
                "input groups (set_output_mapper and input_partitioning list them as `conflicts`). The learner "
                "stopped before sending a membership or equivalence query. Change the abstraction as `next` "
                "says to re-abstract the stored traces.")
        return report

    def _replayed(self, conflict: Conflict) -> dict[str, Any]:
        """Report a conflict and replay its queries alone, to tell parameter classes that behave differently, modelling
        problems and workers that interfere from the system's own nondeterminism (see ``determinism``).

        The experiment's parallel queries stay out of the evidence when a conflicting query was made next to other
        workers and was not replayed to the end.

        :param conflict: First conflicting prefix and its concrete query IDs.
        :return: Conflict or interference report with the replay evidence. Raises Stop, with that report, when the
            experiment had to stop during the replays.
        """
        pending = self.project.store.pending_parallel_queries(self.experiment_id)
        report = conflict_report(self.project, conflict)
        self.unconfirmed = conflict.known_query in pending or conflict.observed_query in pending
        out = determinism.check(self.project, conflict, report, check_running=self.check_running,
                                experiment_id=self.experiment_id, parallel=pending)
        replays = out.get("determinism_check", {})
        if out["kind"] == "interference" or (replays and not replays.keys() & {"replays_stopped", "not_replayed"}):
            self.unconfirmed = False
        if "replays_stopped" in replays:
            try:
                self.check_running()
            except Stop as stop:
                stop.detail["conflict"] = out
                raise
        if out.get("lean") == "system":
            out["suspected_bug"] = from_nondeterminism(self.project, self.experiment_id, self.params, out)
        return out
