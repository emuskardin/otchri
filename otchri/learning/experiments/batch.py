"""Several experiments, one after another: the same feature learned on several input mappers, or several models
verified."""

from __future__ import annotations

import logging
import threading
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable
from pathlib import Path
from typing import Any

from otchri.core.project.project import Project
from otchri.learning.experiments.experiment import Experiment

log = logging.getLogger("otchri")


class Batch(ABC):
    """Runs one experiment per item and keeps the target until the last one has ended. A subclass says how to start an
    experiment, after which one the batch goes on, and how an item is shown."""

    def __init__(self, project: Project, start: Callable[..., Experiment], items: list[dict[str, Any]],
                 params: dict[str, Any]):
        """Create a batch, not started.

        :param project: Project whose input mapper the batch loads, one after another.
        :param start: Starts a child experiment, with the target already reserved.
        :param items: What each experiment is for, in order. The batch adds its ``experiment``.
        :param params: Options shared by the child experiments.
        :return: None.
        """
        self.id = "batch_" + uuid.uuid4().hex[:8]
        self.project, self.start, self.items, self.params = project, start, items, params
        self.status = "running"
        self.error: str | None = None
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True, name=self.id)

    @abstractmethod
    def _start_item(self, item: dict[str, Any]) -> Experiment:
        """:return: The started experiment of an item."""

    @abstractmethod
    def _name(self, item: dict[str, Any]) -> str:
        """:return: What an error calls an item."""

    @abstractmethod
    def _why_stop(self, experiment: Experiment) -> str | None:
        """:return: Why the batch ends after an experiment, or None to go on."""

    @abstractmethod
    def _row(self, item: dict[str, Any]) -> dict[str, Any]:
        """:return: The fields that say what an item is, in front of those of its experiment."""

    @abstractmethod
    def _next(self, experiment_ids: list[str]) -> str | None:
        """:return: What to do when the batch is done, or None."""

    def _run(self) -> None:
        """Run the batch and release its target lease on exit.

        :return: None.
        """
        status = "failed"
        try:
            status = self._run_items()
        finally:
            project = self.project
            with project.target.lock:
                self.status = status
                project.target.release(self.id)

    def _run_items(self) -> str:
        """Start the experiment of each item and wait for it before moving to the next.

        :return: Final batch status.
        """
        for item in self.items:
            if self.stop_event.is_set():
                return "stopped"
            try:
                with self.project.target.access(self.id):
                    experiment = item["experiment"] = self._start_item(item)
            except Exception as exc:  # a batch thread must always end with a status
                self.error = f"{self._name(item)}: {type(exc).__name__}: {exc}"
                return "failed"
            if self.stop_event.is_set():  # stopped while the input mapper loaded
                experiment.stop_event.set()
            experiment.thread.join()
            self.error = self._why_stop(experiment)
            if self.error:
                return "stopped"
        return "done"

    def current(self) -> Experiment | None:
        """Find the most recently started child experiment.

        :return: Latest child experiment, or None before any child has started.
        """
        experiments = [item["experiment"] for item in self.items if "experiment" in item]
        return experiments[-1] if experiments else None

    def stop(self) -> None:
        """Request cancellation of the batch and its current child experiment.

        :return: None.
        """
        self.stop_event.set()
        experiment = self.current()
        if experiment is not None:
            experiment.stop_event.set()

    def brief(self) -> dict[str, Any]:
        """Summarize the batch and each planned or started item.

        :return: Batch status and one row per item.
        """
        rows = []
        for item in self.items:
            row = self._row(item)
            if "experiment" in item:
                brief = item["experiment"].brief()
                row |= {k: v for k, v in brief.items() if k not in ("system_queries", "reused_from_store")}
            rows.append(row)
        out: dict[str, Any] = {"batch_id": self.id, "status": self.status, "experiments": rows}
        if self.error:
            out["error"] = self.error
        if self.status == "done" and (todo := self._next([row["experiment_id"] for row in rows])):
            out["next"] = todo
        return out


class InputMapperBatch(Batch):
    """The same feature learned on several input mappers (implementations, configurations): each input mapper is
    loaded, then
    learned with the same parameters. An experiment that does not finish (it needs refinement, or fails) ends the batch,
    since its abstraction likely needs work on the others too."""

    def __init__(self, project: Project, start: Callable[..., Experiment], input_mappers: list[dict[str, Any]],
                 params: dict[str, Any]):
        """:param project: See Batch.
        :param start: Starts learning on the loaded input mapper.
        :param input_mappers: Ordered input mapper paths, configurations, and optional inheritance references.
        :param params: Learning options shared by the child experiments."""
        super().__init__(project, start, [{"input_mapper": input_mapper} for input_mapper in input_mappers], params)

    def _start_item(self, item: dict[str, Any]) -> Experiment:
        spec = item["input_mapper"]
        loaded = self.project.set_input_mapper(spec["path"], spec.get("config"), same_as=spec.get("same_as"))
        item["input_mapper_id"] = loaded["input_mapper_id"]
        if "same_as" in loaded:
            item["same_as"] = {k: v for k, v in loaded["same_as"].items() if k in ("ok", "reason")}
        return self.start(**self.params)

    def _name(self, item: dict[str, Any]) -> str:
        return item["input_mapper"]["path"]

    def _why_stop(self, experiment: Experiment) -> str | None:
        if experiment.status in ("done", "time_limit"):
            return None
        return f"{experiment.id} ended {experiment.status!r}; the input mappers after it were not learned"

    def _row(self, item: dict[str, Any]) -> dict[str, Any]:
        spec = item["input_mapper"]
        row: dict[str, Any] = {"input_mapper": Path(spec["path"]).name}
        if spec.get("config"):
            row["config"] = spec["config"]
        if "input_mapper_id" in item and "experiment" not in item:
            row["input_mapper_id"] = item["input_mapper_id"]
        if "same_as" in item:
            row["same_as"] = item["same_as"]
        return row

    def _next(self, experiment_ids: list[str]) -> str | None:
        return f"compare_models(experiment_ids={experiment_ids})" if len(experiment_ids) > 1 else None


class VerifyBatch(Batch):
    """The models of several finished experiments, each verified on the input mapper version it was learned with. A
    refuted
    one says nothing about the others, so the batch goes on after it. It ends at one that was stopped, by a call or
    because the budget is used up."""

    def __init__(self, project: Project, start: Callable[..., Experiment], experiment_ids: list[str],
                 params: dict[str, Any]):
        """:param project: See Batch.
        :param start: Loads the input mapper version of the experiment ``verify`` and starts verifying its model.
        :param experiment_ids: The experiments, those of one input mapper version together.
        :param params: Options shared by the child experiments."""
        super().__init__(project, start, [{"verify": experiment_id} for experiment_id in experiment_ids], params)
        self.input_mapper_before = project.input_mapper_id

    def brief(self) -> dict[str, Any]:
        """:return: As for any batch, with ``input_mapper_loaded`` when it ended with another input mapper version
        than before."""
        out = super().brief()
        if self.status != "running" and (loaded := self.project.loaded_instead_of(self.input_mapper_before)):
            out["input_mapper_loaded"] = loaded
        return out

    def _start_item(self, item: dict[str, Any]) -> Experiment:
        return self.start(verify=item["verify"], **self.params)

    def _name(self, item: dict[str, Any]) -> str:
        return f"verify {item['verify']}"

    def _why_stop(self, experiment: Experiment) -> str | None:
        if experiment.status != "stopped":
            return None
        return f"{experiment.id} was stopped; the models after it were not verified"

    def _row(self, item: dict[str, Any]) -> dict[str, Any]:
        return {"verify": item["verify"]}

    def _next(self, experiment_ids: list[str]) -> str | None:
        left = [item["verify"] for item in self.items if item["experiment"].status != "verified"]
        return f"not verified: {', '.join(left)}. See the row of each" if left else None
