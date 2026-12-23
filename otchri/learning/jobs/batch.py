"""The same feature learned on several adapters, one after another."""

from __future__ import annotations

import logging
import threading
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from otchri.core.project import Project
from otchri.learning.jobs.job import LearningJob

log = logging.getLogger("otchri")


class AdapterBatch:
    """The same feature learned on several adapters (implementations, configurations) one after another: each
    adapter is loaded, then learned with the same parameters. A job that does not finish (it needs refinement, or
    fails) ends the batch, since its abstraction likely needs work on the others too."""

    def __init__(self, project: Project, start: Callable[..., LearningJob], adapters: list[dict[str, Any]],
                 params: dict[str, Any]):
        """Create a sequential batch of learning jobs.

        :param project: Project whose adapter the batch loads, one after another.
        :param start: Starts a child job on the loaded adapter, with the target already reserved.
        :param adapters: Ordered adapter paths, configurations, and optional inheritance references.
        :param params: Learning options shared by the child jobs.
        :return: None.
        """
        self.id = "batch_" + uuid.uuid4().hex[:8]
        self.project, self.start, self.params = project, start, params
        self.items: list[dict[str, Any]] = [{"adapter": a} for a in adapters]
        self.status = "running"
        self.error: str | None = None
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True, name=self.id)

    def _run(self) -> None:
        """Run the batch and release its target lease on exit.

        :return: None.
        """
        status = "failed"
        try:
            status = self._run_items()
        finally:
            project = self.project
            with project._target:
                self.status = status
                project.release_target(self.id)

    def _run_items(self) -> str:
        """Load each adapter and wait for its child job before moving to the next.

        :return: Final batch status.
        """
        p = self.project
        for item in self.items:
            spec = item["adapter"]
            if self.stop_event.is_set():
                return "stopped"
            try:
                with p.target_access(self.id):
                    loaded = p.set_input_adapter(spec["path"], spec.get("config"), same_as=spec.get("same_as"))
                    item["adapter_id"] = loaded["adapter_id"]
                    if "same_as" in loaded:
                        item["same_as"] = {k: v for k, v in loaded["same_as"].items() if k in ("ok", "reason")}
                    job = item["job"] = self.start(**self.params)
            except Exception as exc:  # a batch thread must always end with a status
                self.error = f"{spec['path']}: {type(exc).__name__}: {exc}"
                return "failed"
            if self.stop_event.is_set():  # stopped while the adapter loaded
                job.stop_event.set()
            job.thread.join()
            if job.status not in ("done", "time_limit"):
                self.error = f"{job.id} ended {job.status!r}; the adapters after it were not learned"
                return "stopped"
        return "done"

    def current(self) -> LearningJob | None:
        """Find the most recently started child job.

        :return: Latest child job, or None before any child has started.
        """
        jobs = [item["job"] for item in self.items if "job" in item]
        return jobs[-1] if jobs else None

    def stop(self) -> None:
        """Request cancellation of the batch and its current child job.

        :return: None.
        """
        self.stop_event.set()
        job = self.current()
        if job is not None:
            job.stop_event.set()

    def brief(self) -> dict[str, Any]:
        """Summarize the batch and each planned or started item.

        :return: Batch status and one row per adapter.
        """
        rows = []
        for item in self.items:
            spec = item["adapter"]
            row: dict[str, Any] = {"adapter": Path(spec["path"]).name}
            if spec.get("config"):
                row["config"] = spec["config"]
            if "job" in item:
                job: LearningJob = item["job"]
                brief = job.brief()
                row |= {k: v for k, v in brief.items() if k not in ("system_queries", "reused_from_store")}
            elif "adapter_id" in item:
                row["adapter_id"] = item["adapter_id"]
            if "same_as" in item:
                row["same_as"] = item["same_as"]
            rows.append(row)
        out: dict[str, Any] = {"batch_id": self.id, "status": self.status, "jobs": rows}
        if self.error:
            out["error"] = self.error
        return out
