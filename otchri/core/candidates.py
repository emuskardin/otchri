"""Finding candidates: behaviour a check, a property or the fuzzer flagged, kept until runs on the system decide it.

A candidate lists the runs that would show it (``expect``, see ``otchri.analysis.replay.expected_run``): per run,
the adapter and mapper versions, input groups, input word and the outputs that confirm it. A model check predicts
them. A confirmed property violation, a fuzz deviation or a nondeterminism report can start ``reproduced``.
``run_word(candidate=...)`` replays every expected run, ``record_finding(candidate_id=...)`` turns a reproduced
candidate into a finding.

Status: ``open`` → ``reproduced`` | ``not_reproduced`` → ``recorded`` | ``dismissed``. A replay that misses does not
take back a reproduction: a rare race need not recur. ``reproduced`` is also a field of its own, since a decision
replaces the status: a question can be recorded without it, a finding cannot.

A decision follows the entries recorded from the candidate (``follow_entries``): ``recorded`` while one of them
stands, ``dismissed`` once all are retracted.

A candidate is its behaviour: the runs it expects, with their adapter and mapper versions, input word,
the groups used in that word, outputs and fuzz values.
Whatever flags the same behaviour again, a later job's property or another check, adds its jobs and runs to the
candidate already kept, which keeps its ID and its decision. A new candidate with the word of earlier ones, but
other outputs or another adapter version (another abstraction level), names them in ``same_word_as``.
"""

from __future__ import annotations

import json
import threading
from typing import Any

from otchri.core.inputs import InputAbstraction
from otchri.core.store import TraceStore

OPEN, REPRODUCED, NOT_REPRODUCED, RECORDED, DISMISSED = "open", "reproduced", "not_reproduced", "recorded", "dismissed"
STATUSES = (OPEN, REPRODUCED, NOT_REPRODUCED, RECORDED, DISMISSED)
REPLAY_CONTEXT = ("mapper_id", "input_partition")


class Candidates:
    """The project's candidates, kept in the store's metadata."""

    def __init__(self, store: TraceStore):
        """:param store: Project trace store."""
        self.store = store
        self._lock = threading.RLock()
        self._settle_older()

    def _settle_older(self) -> None:
        """Say of each candidate saved before ``reproduced`` was a field whether a run had shown it.

        Its saved status does not tell, since a question took ``recorded`` like a finding, nor do its replays, which
        may have missed. The event log has every status it went through. A question that a replay showed only after it
        was recorded kept its status, so it counts as not shown and needs another replay.

        :return: None.
        """
        found = self.all()
        older = [c for c in found if "reproduced" not in c]
        if not older:
            return
        shown = {e["data"]["id"] for e in self.store.events(kind="candidate") if e["data"].get("status") == REPRODUCED}
        for c in older:
            c["reproduced"] = c["status"] == REPRODUCED or c["id"] in shown
        self.store.set_meta("candidates", found)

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

    def same_word(self, c: dict[str, Any]) -> dict[str, str]:
        """The decision, or else the status, of each earlier candidate with the same word as ``c``.

        :param c: A candidate.
        :return: Decision or status by candidate ID; empty when none shares its word.
        """
        if not c.get("same_word_as"):
            return {}
        earlier = {e["id"]: e for e in self.all()}
        return {cid: decision(earlier[cid]) or earlier[cid]["status"] for cid in c["same_word_as"] if cid in earlier}

    def get(self, cid: str) -> dict[str, Any]:
        """Read one candidate.

        :param cid: Candidate ID.
        :return: The candidate. Raises ValueError for an unknown ID.
        """
        for c in self.all():
            if c["id"] == cid:
                return c
        raise ValueError(f"no candidate {cid}: project_summary(section='candidates') lists them")

    def _input_partition(self, expected: dict[str, Any], partition: dict[str, Any] | None) -> dict[str, Any] | None:
        """Resolve the groups used by this run, including groups fitted to its saved adapter."""
        if partition is None:
            return None
        grouped = {symbol for symbol in expected["word"] if "[" in symbol and symbol.endswith("]")}
        if not grouped:
            return {}
        adapter = self.store.adapter(expected["adapter_id"])
        if adapter is None:
            return partition
        inputs = InputAbstraction(adapter["inputs"], adapter["params"], partition)
        try:
            return {symbol: inputs.resolve(symbol)[1] for symbol in grouped}
        except ValueError:
            return partition

    def _replay_context(self, expect: list[dict[str, Any]]) -> list[tuple[str | None, dict[str, Any] | None]]:
        """Compare only the mapper and input groups that can affect the expected run."""
        return [(e.get("mapper_id"), self._input_partition(e, e.get("input_partition"))) for e in expect]

    def expected_with_context(self, candidate: dict[str, Any]) -> list[dict[str, Any]]:
        """Recover missing replay context when the candidate's linked evidence agrees on it."""
        expect = [dict(e) for e in candidate["expect"]]
        if all(all(key in e for key in REPLAY_CONTEXT) for e in expect):
            return expect
        runs = [r for run_id in candidate["run_ids"] if (r := self.store.run(run_id)) is not None]
        job_ids = set(candidate["job_ids"]) | {r["job_id"] for r in runs if "job_id" in r}
        params = {jid: p for jid in job_ids if (p := self.store.learning_params(jid)) is not None}
        linked = [params[jid] for jid in candidate["job_ids"] if jid in params]
        source = candidate["source"]
        for e in expect:
            aid = e["adapter_id"]
            versions = [p for p in linked if p.get("adapter_id") == aid]
            if not versions and (source in ("property", "nondeterminism") or source.startswith("fuzz:")):
                # The job can confirm inherited evidence or fuzz the same model on a different adapter.
                versions = linked
            if not versions:
                versions = [params[jid] for r in runs if r["adapter_id"] == aid
                            and (jid := r.get("job_id")) in params]
            for key in REPLAY_CONTEXT:
                if key not in e and versions and key in versions[0]:
                    value = versions[0][key]
                    if key == "input_partition":
                        groups = self._input_partition(e, value)
                        agrees = all(self._input_partition(e, p.get(key)) == groups for p in versions[1:])
                    else:
                        agrees = all(p.get(key) == value for p in versions[1:])
                    if agrees:
                        e[key] = value
        return expect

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
        context = self._replay_context(expect)
        with self._lock:
            found = self.all()
            for c in found:
                if behaviour(c["expect"]) != key:
                    continue
                saved = self.expected_with_context(c)
                if self._replay_context(saved) != context:
                    continue
                more_jobs = [j for j in job_ids if j not in c["job_ids"]]
                more_runs = [r for r in run_ids or [] if r not in c["run_ids"]]
                first_shown = status == REPRODUCED and not was_reproduced(c)
                shown_now = status == REPRODUCED and c["status"] in (OPEN, NOT_REPRODUCED)
                saved = [old | {"steps": new["steps"]} if "steps" in new and (shown_now or "steps" not in old) else old
                         for old, new in zip(saved, expect, strict=True)]
                if more_jobs or more_runs or first_shown or saved != c["expect"]:
                    c["reproduced"] = first_shown or was_reproduced(c)
                    c["job_ids"] += more_jobs
                    c["run_ids"] += more_runs
                    c["expect"] = saved
                    if shown_now:
                        c["status"] = REPRODUCED
                    self.store.set_meta("candidates", found)
                    self.store.log_event("candidate", {"id": c["id"], "job_ids": c["job_ids"],
                                                       "run_ids": c["run_ids"], "status": c["status"],
                                                       "reproduced": c["reproduced"], "expect": saved})
                return c
            entry = {"id": f"c{len(found) + 1}", "source": source, "title": title, "status": status,
                     "reproduced": status == REPRODUCED, "job_ids": list(job_ids), "expect": expect,
                     "run_ids": list(run_ids or []), "replays": 0}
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

    def record_replay(self, cid: str, expect: list[dict[str, Any]], run_ids: list[int],
                      matched: bool) -> dict[str, Any]:
        """Save the replay while retaining decisions and evidence added while the target was running."""
        with self._lock:
            candidate = self.get(cid)
            status = candidate["status"]
            if status in (OPEN, NOT_REPRODUCED):
                status = REPRODUCED if matched else NOT_REPRODUCED
            expect = [replayed | saved for replayed, saved in zip(expect, candidate["expect"], strict=True)]
            return self.update(cid, status=status, reproduced=matched or was_reproduced(candidate), expect=expect,
                               replays=candidate["replays"] + 1,
                               run_ids=list(dict.fromkeys(candidate["run_ids"] + run_ids)))

    def follow_entries(self, entry: dict[str, Any], entries: list[dict[str, Any]]) -> None:
        """Bring the candidates of a saved entry in line with the entries recorded from them.

        :param entry: The finding, note or question just saved, with its ``candidates``.
        :param entries: Every entry of the project, the saved one included.
        :return: None.
        """
        if not entry.get("candidates"):
            return
        with self._lock:
            found = self.all()
            for c in found:
                if c["id"] not in entry["candidates"]:
                    continue
                standing = [e["id"] for e in entries
                            if e["kind"] != "retracted" and c["id"] in candidates_of(e, found)]
                decided = {"status": RECORDED if standing else DISMISSED,
                           "finding": entry["id"] if entry["id"] in standing or not standing else standing[-1]}
                if standing:
                    c.pop("reason", None)  # why it was dismissed, when an entry brings it back
                c.update(decided)
                self.store.log_event("candidate", {"id": c["id"], **decided})
            self.store.set_meta("candidates", found)


def candidates_of(entry: dict[str, Any], candidates: list[dict[str, Any]]) -> list[str]:
    """The candidates an entry was recorded from.

    :param entry: A finding, note or question.
    :param candidates: Every candidate, for entries saved before they listed their own.
    :return: Candidate IDs, oldest first.
    """
    return entry.get("candidates") or [c["id"] for c in candidates if c.get("finding") == entry["id"]]


def was_reproduced(candidate: dict[str, Any]) -> bool:
    """Whether a run has shown the candidate, whatever was decided about it since.

    :param candidate: Saved candidate.
    :return: True once a run gave the expected outputs.
    """
    return candidate["reproduced"]


def require_reproduced(candidate: dict[str, Any]) -> None:
    """Refuse a finding from a candidate that no run has shown.

    :param candidate: Saved candidate to record.
    :return: None. Raises ValueError saying how to show it.
    """
    require_comparable_runs(candidate)
    if not was_reproduced(candidate):
        raise ValueError(f"no run has shown candidate {candidate['id']} (status {candidate['status']}): replay it "
                         f"with run_word(candidate='{candidate['id']}') first, or record it as a question")


def require_comparable_runs(candidate: dict[str, Any]) -> None:
    """Reject older comparison candidates whose projected runs cannot demonstrate a difference.

    :param candidate: Saved candidate to replay or record.
    :return: None.
    """
    if candidate.get("source") != "check_model:equivalent":
        return
    runs = candidate["expect"]
    if len(runs) == 2 and runs[0]["word"] == runs[1]["word"] and runs[0]["outputs"] != runs[1]["outputs"]:
        return
    raise ValueError(f"candidate {candidate['id']} needs differing outputs on the same replay word: "
                     "compare models learned with matching bounds")


def behaviour(expect: list[dict[str, Any]]) -> str:
    """Identify expected runs for comparison before resolving their replay context."""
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
