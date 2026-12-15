"""Finding candidates: behaviour a check, a property or the fuzzer flagged, kept until runs on the system decide it.

A candidate lists the runs that would show it (``expect``, see ``otchri.analysis.replay.expected_run``): per run,
the adapter version, the input word and the outputs that confirm it. A model check predicts them; a confirmed
property violation, a fuzz deviation or a nondeterminism report saw them already, and starts ``reproduced``.
``run_word(candidate=...)`` replays every expected run, ``record_finding(candidate_id=...)`` turns a reproduced
candidate into a finding.

Status: ``open`` → ``reproduced`` | ``not_reproduced`` → ``recorded`` | ``dismissed``. A replay that misses does not
take back a reproduction: a rare race need not recur.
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
        """Add a candidate, or return the one already kept for the same source, jobs and runs.

        :param source: What flagged it (``check_model:never``, ``property``, ``fuzz``, ``nondeterminism``, ...).
        :param title: One line saying what it shows.
        :param expect: The runs that show it (``otchri.analysis.replay.expected_run``).
        :param job_ids: Jobs whose models or runs it comes from.
        :param status: ``open``, or ``reproduced`` when the system already showed it.
        :param run_ids: Runs that already showed it.
        :return: The candidate.
        """
        expect = [e for e in expect if e["word"]]
        key = json.dumps([source, sorted(job_ids), [[e["adapter_id"], e["word"], e["outputs"]] for e in expect]])
        with self._lock:
            found = self.all()
            for c in found:
                if c["key"] == key:
                    return c
            entry = {"id": f"c{len(found) + 1}", "source": source, "title": title, "status": status,
                     "job_ids": list(job_ids), "expect": expect, "run_ids": list(run_ids or []), "replays": 0,
                     "key": key}
            self.store.set_meta("candidates", [*found, entry])
            self.store.log_event("candidate", {k: v for k, v in entry.items() if k != "key"})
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


def shown(c: dict[str, Any]) -> dict[str, Any]:
    """A candidate as a tool shows it, without its internal key and concrete steps."""
    expect = [{k: v for k, v in e.items() if k not in ("steps", "values")} for e in c["expect"]]
    return {k: v for k, v in c.items() if k != "key"} | {"expect": expect}
