"""What a learning experiment has done so far, kept in the project's event log.

Experiments outlive the session: every experiment's events (parameters, hypotheses, final model, report) are in the
event log, and a new session restores them, so models learned earlier can still be read, compared and checked without
learning them again.
"""

from __future__ import annotations

import threading
import time
import uuid
from typing import Any, Self

from otchri.core.bounds import Bounds
from otchri.core.inputs import InputAbstraction
from otchri.core.project.project import Project

# the status an experiment ends with, by the type of its last event (an experiment with none of these was cut off by the
# session's end)
END_STATUS = {"final": "done", "time_limit": "time_limit", "refinement": "needs_refinement", "stopped": "stopped",
              "failed": "failed", "verified": "verified", "not_tested": "not_tested", "refuted": "refuted"}
FINISHED = ("done", "time_limit", "verified", "not_tested")  # statuses with a model to work with
PHASE_COUNTERS = {"reused_from_store": "reused", "synthetic_steps": "synthetic_steps",
                  "oracle_comparisons": "compared", "oracle_passes": "passed"}


class ExperimentRecord:
    """The events of an experiment, and what they add up to: its status, models, labels and costs."""

    def __init__(self, project: Project, params: dict[str, Any]):
        """Start an empty record.

        :param project: Project whose event log keeps it.
        :param params: Validated learning options and input mapper and output mapper IDs.
        """
        self.id = "experiment_" + uuid.uuid4().hex[:8]
        self.project, self.params = project, params
        self.earlier = False  # restored from an earlier session's event log
        self.status = "running"
        self.events: list[dict[str, Any]] = []
        self.report: dict[str, Any] | None = None
        self.error: str | None = None
        self.started_at = time.time()
        self.ended_at: float | None = None  # when the experiment reached its final status: its duration stops there
        # SUL work counters. Experiment-wide live usage also includes queries outside the SUL and comes from the store.
        self.counts = {"queries": 0, "steps": 0, "reused": 0, "skipped_steps": 0,
                       "synthetic_steps": 0, "compared": 0, "passed": 0}
        self.stats: dict[str, Any] = {}
        # what it learns with
        self.abstraction: InputAbstraction | None = None
        specs = params.get("bounds")
        self.bounds = Bounds(specs, params.get("alphabet")) if specs else None  # validated when the experiment started
        self.workers = 1  # input mapper workers in use (params["workers"] is what was asked for)
        self.independence: dict[str, Any] | None = None
        self.violations_reported = 0  # confirmed property violations that experiment_status has returned
        # models
        self.round = 0
        self.model: dict[str, Any] | None = None
        self._latest: dict[str, Any] | None = None  # the latest hypothesis (earlier ones are in the event log)
        self._model_event: int | None = None
        self.labels: dict[str, str] = {}
        self._labels_lock = threading.Lock()
        # the phase it is in, and what the earlier ones cost
        self.phase = "starting"
        self._phase_started: tuple[float, int, dict[str, int]] | None = None
        self._phase_query_id = 0
        self._closed_phase_queries = 0
        # the equivalence tests of the latest hypothesis
        self._eq_base: tuple[int, int] | None = None  # completed and passed before the latest hypothesis
        self._eq_planned = 0
        self._cex_tests: list[int] = []  # per refuted hypothesis: equivalence tests it took to find the counterexample

    # -- restoring -----------------------------------------------------------------------------------------------
    @classmethod
    def restore(cls, project: Project, experiment_id: str, events: list[dict[str, Any]]) -> Self:
        """Rebuild a historical experiment from events, marking an unfinished query interrupted.

        :param project: Project that owns the event store.
        :param experiment_id: Persisted experiment ID.
        :param events: Ordered event records starting with the experiment's admission or start.
        :return: Historical experiment with its latest saved hypothesis and status.
        """
        first, last = events[0]["data"], events[-1]["data"]
        experiment = cls(project, first["params"])
        experiment.id, experiment.earlier, experiment.started_at = experiment_id, True, first["t"]
        experiment.ended_at = last["t"]  # an earlier experiment is never running: it ended with its last event
        experiment.counts.update({k: last.get(k, 0) for k in experiment.counts})
        for record in events:
            experiment._restore_event(record["id"], record["data"])
        experiment.status = experiment.phase = END_STATUS.get(last["type"], "interrupted")
        if experiment.status in FINISHED and "model" in last:
            experiment.model = last["model"]
        experiment.report, experiment.error = last.get("report"), last.get("error")
        input_mapper = project.store.input_mapper(first["params"]["input_mapper_id"])
        if input_mapper is not None:  # merge candidates and the hint to fuzz need the inputs as they were
            experiment.abstraction = InputAbstraction(input_mapper["inputs"], input_mapper["params"],
                                                      first["params"].get("input_partition"))
        return experiment

    def _restore_event(self, event_id: int, event: dict[str, Any]) -> None:
        """Bring back what one saved event says about the experiment.

        :param event_id: ID of its record.
        :param event: The event.
        :return: None.
        """
        if "model" in event:
            self._latest = event["model"]
            self._model_event = event_id
        if event["type"] == "hypothesis":
            self.round = event["round"]
            if "compared" in event and "passed" in event:
                self._eq_base = (event["compared"], event["passed"])
                self._eq_planned = event.get("planned", self._planned_tests(event["states"]))
        if event["type"] == "independence":
            self.independence = event.get("result")
            if self.independence is None:  # Older experiment events kept only the flattened isolation result.
                other_fields = (*self.counts, "type", "experiment", "t")
                self.independence = {field: value for field, value in event.items() if field not in other_fields}
            self.workers = self.params.get("workers", 1) if self.independence["ok"] else 1
        self.events.append({field: value for field, value in event.items() if field != "model"})

    # -- events --------------------------------------------------------------------------------------------------
    def _emit(self, event: dict[str, Any]) -> None:
        """Persist a learning event and update the status visible to pollers.

        :param event: Event payload before its timestamp and counters are added.
        :return: None.
        """
        kind = event["type"]
        if kind in END_STATUS:
            self._finish_phase()
        if kind == "hypothesis":
            self._eq_base = (self.counts["compared"], self.counts["passed"])
            self._eq_planned = event.get("planned", self._planned_tests(event["states"]))
        event = {"experiment": self.id, **event, "t": time.time(), **self.counts}
        if kind in END_STATUS:
            self.ended_at = event["t"]
        event_id = self.project.store.log_event("learning", event)
        if "model" in event:
            self._latest = event["model"]
            self._model_event = event_id
            event = {k: v for k, v in event.items() if k != "model"}  # in memory, only the latest model is kept
        self.events.append(event)

    def _planned_tests(self, states: int) -> int:
        """Estimate the size of the upcoming equivalence check, for an event that does not say.

        :param states: Number of states in the current hypothesis.
        :return: Approximate test count shown in progress.
        """
        scenarios = 0 if self.params["oracle"] == "random_w" else len(self.params["scenarios"])
        walks = 0 if self.params["oracle"] == "scenarios" else self.params["walks_per_state"] * states
        # experiments before 0.2.0 had such walks
        return walks + scenarios * (1 + self.params.get("walks_per_scenario", 0))

    @property
    def violations(self) -> dict[str, dict[str, Any]]:
        """Collect the property violations confirmed on the system.

        :return: By property name the word, outputs and query of its first violation, and the ``suspected_bugs`` of
            all of them.
        """
        out: dict[str, dict[str, Any]] = {}
        for event in self.events:
            if event["type"] == "property_violation":
                shortest = {k: event[k] for k in ("word", "outputs", "query_id") if k in event}
                entry = out.setdefault(event["property"], shortest | {"suspected_bugs": []})
                if event.get("suspected_bug"):
                    entry["suspected_bugs"].append(event["suspected_bug"])
        return out

    # -- models --------------------------------------------------------------------------------------------------
    @property
    def latest_model(self) -> dict[str, Any] | None:
        """Read the most recent serialized hypothesis.

        :return: Final model if available, otherwise the latest hypothesis or None.
        """
        return self.model if self.model is not None else self._latest

    def label_states(self, labels: dict[str, str]) -> dict[str, str]:
        """Persist labels for the experiment's stable model snapshot.

        :param labels: Display names keyed by state ID.
        :return: Labels attached to this snapshot after the update.
        """
        with self._labels_lock:
            if self.status == "running":
                raise ValueError("the experiment is still running and its states can change: wait for it to finish, or "
                                 "stop_experiment, then label them")
            model = self.latest_model
            if model is None or self._model_event is None:
                raise ValueError("the experiment has no model to label")
            known = {state["id"] for state in model["states"]}
            unknown = sorted(set(labels) - known)
            if unknown:
                raise ValueError(f"unknown states {unknown}")
            updated = self.labels | labels
            self.project.store.log_event("labels", {
                "experiment": self.id, "model_event": self._model_event, "labels": updated,
            })
            self.labels = updated
            return updated.copy()

    # -- phases --------------------------------------------------------------------------------------------------
    def _set_phase(self, phase: str) -> None:
        """Close the preceding phase and begin measuring the next one."""
        if phase == self.phase and self._phase_started is not None:
            return
        self._finish_phase()
        self.phase = phase
        round_number = self.round + 1 if phase == "membership" else self.round
        self._phase_started = (time.time(), round_number, self.counts.copy())

    def _finish_phase(self) -> None:
        """Persist a phase's boundaries and costs, including failed or diagnostic queries."""
        if self._phase_started is None:
            return
        started, round_number, before = self._phase_started
        self._phase_started = None
        self._phase_query_id, usage = self.project.store.experiment_query_usage(self.id, after=self._phase_query_id)
        cost = {name: self.counts[counter] - before[counter] for name, counter in PHASE_COUNTERS.items()}
        cost.update(system_queries=sum(row["queries"] for row in usage.values()),
                    system_steps=sum(row["steps"] for row in usage.values()))
        self._closed_phase_queries += cost["system_queries"]
        self._emit({"type": "phase", "phase": self.phase, "round": round_number, "started_at": started, "cost": cost})

    def _recorded_queries(self) -> int:
        """Count committed queries, scanning only the queries since the last phase boundary."""
        _, usage = self.project.store.experiment_query_usage(self.id, after=self._phase_query_id)
        return self._closed_phase_queries + sum(row["queries"] for row in usage.values())
