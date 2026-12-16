"""Finding candidates: behaviour a check, a property or the fuzzer flagged, kept until runs on the system decide it.

A candidate lists the runs that would show it (``expect``, see ``otchri.analysis.replay.expected_run``): per run,
the adapter version, the input word and the outputs that confirm it. A model check predicts them; a confirmed
property violation, a fuzz deviation or a nondeterminism report saw them already, and starts ``reproduced``.
``run_word(candidate=...)`` replays every expected run, ``record_finding(candidate_id=...)`` turns a reproduced
candidate into a finding.

Status: ``open`` → ``reproduced`` | ``not_reproduced`` → ``recorded`` | ``dismissed``. A replay that misses does not
take back a reproduction: a rare race need not recur.

A candidate is its behaviour: the runs it expects, with their adapter version, word, outputs and fuzz values.
Whatever flags the same behaviour again, a later job's property or another check, adds its jobs and runs to the
candidate already kept, which keeps its ID and its decision. A new candidate with the word of earlier ones, but
other outputs or another adapter version (another abstraction level), names them in ``same_word_as``.
"""

from __future__ import annotations

import json
import threading
from typing import Any

from otchri.core.store import TraceStore

OPEN, REPRODUCED, NOT_REPRODUCED, RECORDED, DISMISSED = "open", "reproduced", "not_reproduced", "recorded", "dismissed"
STATUSES = (OPEN, REPRODUCED, NOT_REPRODUCED, RECORDED, DISMISSED)


class Candidates:
    """The project's candidates, kept in the store's metadata."""

    def __init__(self, store: TraceStore):
        """:param store: Project trace store."""
        self.store = store
        self._lock = threading.Lock()

    def all(self, status: str | None = None) -> list[dict[str, Any]]:
        """Read the candidates.

        :param status: Only candidates with this status, or None for all.
        :return: Candidate records, oldest first.
        """
        found = self.store.get_meta("candidates", [])
        return [c for c in found if status is None or c["status"] == status]

    def counts(self) -> dict[str, int]:
        """Number of candidates per status, statuses without any left out."""
        out: dict[str, int] = {}
        for c in self.all():
            out[c["status"]] = out.get(c["status"], 0) + 1
        return out

    def get(self, cid: str) -> dict[str, Any]:
        """Read one candidate.

        :param cid: Candidate ID.
        :return: The candidate. Raises ValueError for an unknown ID.
        """
        for c in self.all():
            if c["id"] == cid:
                return c
        raise ValueError(f"no candidate {cid}: project_summary(section='candidates') lists them")

    def add(self, source: str, title: str, expect: list[dict[str, Any]], *, job_ids: list[str],
            status: str = OPEN, run_ids: list[int] | None = None) -> dict[str, Any]:
        """Add a candidate, or add the jobs and runs to the one kept for the same behaviour.

        A behaviour seen again keeps its decision (recorded, dismissed); an open or not reproduced one becomes
        reproduced when the system has now shown it.

        :param source: What flagged it (``check_model:never``, ``property``, ``fuzz``, ``nondeterminism``, ...).
        :param title: One line saying what it shows.
        :param expect: The runs that show it (``otchri.analysis.replay.expected_run``).
        :param job_ids: Jobs whose models or runs it comes from.
        :param status: ``open``, or ``reproduced`` when the system already showed it.
        :param run_ids: Runs that already showed it.
        :return: The candidate.
        """
        expect = [e for e in expect if e["word"]]
        key = behaviour(expect)
        with self._lock:
            found = self.all()
            for c in found:
                if behaviour(c["expect"]) != key:
                    continue
                more_jobs = [j for j in job_ids if j not in c["job_ids"]]
                more_runs = [r for r in run_ids or [] if r not in c["run_ids"]]
                shown_now = status == REPRODUCED and c["status"] in (OPEN, NOT_REPRODUCED)
                if more_jobs or more_runs or shown_now:
                    c["job_ids"] += more_jobs
                    c["run_ids"] += more_runs
                    if shown_now:
                        c["status"] = REPRODUCED
                    self.store.set_meta("candidates", found)
                    self.store.log_event("candidate", {"id": c["id"], "job_ids": c["job_ids"],
                                                       "run_ids": c["run_ids"], "status": c["status"]})
                return c
            entry = {"id": f"c{len(found) + 1}", "source": source, "title": title, "status": status,
                     "job_ids": list(job_ids), "expect": expect, "run_ids": list(run_ids or []), "replays": 0}
            words = [e["word"] for e in expect]
            related = [c["id"] for c in found if [e["word"] for e in c["expect"]] == words]
            if related:  # the same inputs with other outputs or on another adapter version: often another level
                entry["same_word_as"] = related
            self.store.set_meta("candidates", [*found, entry])
            self.store.log_event("candidate", entry)
        return entry

    def update(self, cid: str, **fields: Any) -> dict[str, Any]:
        """Change fields of a candidate.

        :param cid: Candidate ID.
        :param fields: New values.
        :return: The updated candidate.
        """
        if "status" in fields and fields["status"] not in STATUSES:
            raise ValueError(f"status must be one of {STATUSES}")
        with self._lock:
            found = self.all()
            entry = next((c for c in found if c["id"] == cid), None)
            if entry is None:
                raise ValueError(f"no candidate {cid}")
            entry.update(fields)
            self.store.set_meta("candidates", found)
            self.store.log_event("candidate", {"id": cid, **fields})
        return entry


def behaviour(expect: list[dict[str, Any]]) -> str:
    """What makes two candidates the same: per expected run, adapter version, word, outputs, fuzz values and
    whether it must fail. Concrete steps, drawn on the first replay, do not count."""
    return json.dumps([[e["adapter_id"], e["word"], e["outputs"], e.get("values"), bool(e.get("error"))]
                       for e in expect], sort_keys=True, default=str)


def shown(c: dict[str, Any]) -> dict[str, Any]:
    """A candidate as a tool shows it, without its internal key and concrete steps."""
    expect = [{k: v for k, v in e.items() if k not in ("steps", "values")} for e in c["expect"]]
    return {k: v for k, v in c.items() if k != "key"} | {"expect": expect}


def decision(c: dict[str, Any]) -> str | None:
    """Describe a recorded or dismissed candidate's decision."""
    if c["status"] == RECORDED and c.get("finding"):
        return f"recorded as {c['finding']}"
    if c["status"] in (RECORDED, DISMISSED):
        return c["status"]
    return None
