"""What a learning job reports about itself: progress while it runs, and its status and notes when it ends."""

from __future__ import annotations

import time
from collections import Counter
from typing import Any

from otchri.analysis import structure
from otchri.analysis.model import model_from_dict
from otchri.core import candidates
from otchri.core.project import TARGET_CHANGED
from otchri.learning.checks import hypothesis, verdicts
from otchri.learning.heuristics import growth
from otchri.learning.system import oracles

FEATURE_SIZE = 8  # more inputs than this in one job: suggest learning one feature at a time
DEFAULT_LIKELY_FINAL_FACTOR = 2  # a hypothesis that passed this many times more tests than any earlier check...
DEFAULT_LIKELY_FINAL_MIN_TESTS = 20  # ...and at least this many, is reported as likely final when time runs out
CHECK_ROUNDS_SHOWN = 5  # verbose job_status: the checks of this many latest rounds
FINISHED = ("done", "time_limit", "verified", "not_tested")  # statuses with a model to work with
PHASE_SUMMARIES = {"preflight": "checking stored evidence before learning or verification",
                   "worker_isolation": "setting up workers and checking isolation",
                   "hypothesis": "inspecting the current hypothesis",
                   "diagnose": "checking a growing input segment on the system",
                   "properties": "checking properties on the current hypothesis",
                   "stored_traces": "comparing the hypothesis with stored traces",
                   "diagnose_conflict": "diagnosing conflicting observations"}


def duration(seconds: float) -> str:
    """Format a duration for a learning progress message.

    :param seconds: Elapsed seconds.
    :return: Whole seconds, with a minute component when needed.
    """
    m, s = divmod(int(seconds), 60)
    return f"{m}m{s:02d}s" if m else f"{s}s"


def event_cause(event: dict[str, Any]) -> str:
    """Extract a short reason for a job event.

    :param event: Event that may contain a refinement report.
    :return: Parenthesized reason, or an empty string.
    """
    report = event.get("report")
    return f" ({report.get('kind')}: {report.get('cause', '')})" if isinstance(report, dict) else ""


class JobProgress:
    """Progress, status and notes of a ``LearningJob``, from its events and counters."""

    def _planned_tests(self, states: int) -> int:
        """Estimate the size of the upcoming equivalence check.

        :param states: Number of states in the current hypothesis.
        :return: Approximate test count shown in progress.
        """
        oracle = self.params["oracle"]
        scenarios = len(self.params["scenarios"])
        if oracle == "scenarios":
            return scenarios
        random_walks = self.params["walks_per_state"] * states
        if oracle == "combined":
            walks_per_scenario = self.params.get("walks_per_scenario", oracles.DEFAULT_WALKS_PER_SCENARIO)
            return random_walks + (1 + walks_per_scenario) * scenarios
        return random_walks

    @property
    def verification_ready(self) -> bool:
        """Whether the job offers a saved model that can be used as a verification source."""
        return self.status in FINISHED and self.model is not None

    @property
    def checks_completed(self) -> bool:
        """Whether the job's model passed every configured check; any other model is provisional."""
        return self.status in ("done", "verified", "not_tested")

    def provisional(self) -> dict[str, Any] | None:
        """Describe the job's model for a tool that reads it, when the job did not finish its checks.

        :return: Job ID, status and, after a time limit, ``likely_final``; None when the checks completed.
        """
        if self.checks_completed:
            return None
        mark: dict[str, Any] = {"job_id": self.id, "status": self.status}
        if "likely_final" in (self.report or {}):
            mark["likely_final"] = self.report["likely_final"]
        return mark

    def _oracle_progress(self) -> dict[str, int] | None:
        """The latest hypothesis's completed comparisons, including any counterexample."""
        if self._eq_base is None:
            return None
        compared, passed = self._eq_base
        counts = self.counts.copy()
        return {"completed": counts["compared"] - compared, "passed": counts["passed"] - passed,
                "planned": self._eq_planned}

    def _stored_verification(self, real: int) -> bool:
        """Identify a model that a verify job checked against stored evidence without live runs."""
        return (self.status in ("verified", "not_tested") and self._eq_base is not None and real == 0
                and any(e.get("seeded_traces", 0) for e in self.events))

    def _live_usage(self) -> dict[str, dict[str, int]]:
        """Report attributed usage, preserving any additional totals saved by an older job."""
        _, usage = self.project.store.job_run_usage(self.id)
        if self.earlier and "compared" not in self.events[-1]:
            missing = {key: max(0, self.counts[key] - sum(row[key] for row in usage.values()))
                       for key in ("queries", "steps")}
            if any(missing.values()):
                usage["unattributed"] = missing
        return usage

    def progress(self, real: int | None = None) -> dict[str, Any]:
        """Summarize learning progress and recent hypothesis growth.

        :return: Progress fields and a short human-readable summary.
        """
        events = [e for e in self.events if e["type"] == "hypothesis"]
        hyps = [e["states"] for e in events]
        elapsed = (self.ended_at or time.time()) - self.started_at
        if real is None:
            real = sum(row["queries"] for row in self._live_usage().values())
        out: dict[str, Any] = {"phase": self.phase, "round": self.round, "elapsed_s": round(elapsed),
                               "queries_per_s": round(real / elapsed, 1) if elapsed else 0.0,
                               "states_per_round": hyps[-12:]}
        if self.status != "running":
            out["phase"] = self.status
            summary = (f"{self.status}: {hyps[-1] if hyps else 0} states after {self.round} "
                       f"round{'' if self.round == 1 else 's'}")
            if self._stored_verification(real):
                summary += ", checked with stored evidence"
        elif self.phase == "equivalence" and hyps:
            done = self._oracle_progress()["completed"]
            out["equivalence_tests"] = {"done": done, "planned": self._eq_planned}
            summary = (f"round {self.round}: checking the {hyps[-1]}-state hypothesis, test {done} of "
                       f"~{self._eq_planned}")
        elif self.phase == "membership":
            summary = (f"round {self.round + 1}: refining the hypothesis after a counterexample" if self.round
                       else "building the first hypothesis")
        elif self.phase in PHASE_SUMMARIES:
            summary = PHASE_SUMMARIES[self.phase]
            if self.phase in ("hypothesis", "diagnose", "properties", "stored_traces"):
                summary = f"round {self.round}: {summary}"
        elif self.params.get("verify"):
            summary = f"loading the model of {self.params['verify']}"
        else:
            summary = "building the first hypothesis"
        summary += f", {real} live quer{'y' if real == 1 else 'ies'} ({out['queries_per_s']}/s)"
        if self.counts["reused"]:
            summary += f", {self.counts['reused']} answered by stored traces"
        summary += f", {duration(elapsed)}"
        if self.workers > 1:
            out["workers"] = self.workers
            summary += f", {self.workers} workers"
        violated = len(self.violations)
        if violated:
            summary += f", {violated} property violation{'s' if violated > 1 else ''} confirmed"
            if self.status == "verified":
                summary += " (the model matches the system; the system breaks the property)"
        limit = self.params.get("time_limit_s")
        if limit and self.status == "running":
            out["time_left_s"] = max(0, round(limit - elapsed))
            summary += f", {duration(out['time_left_s'])} left"
        history = [{tuple(c["segment"]): c["tail"] for c in e.get("pumps", ())} for e in events]
        rounds = self.params.get("counter_rounds", hypothesis.DEFAULT_COUNTER_ROUNDS)
        counting = growth.counting(history, rounds)
        if counting and not self.params.get("stop_on_counter", True):  # otherwise the growth check is on it
            seg, tails = counting[0]
            out["growth"] = {"segment": list(seg), "chain_tails": tails}
            out["warning"] = (
                f"Repeating {list(seg)} reached more new states in each of the last {rounds} "
                f"hypotheses (chain tails {tails}): the model is counting it. Learning assumes the system, as your"
                " abstraction shows it, is finite-state (regular). Behaviour that depends on an unbounded count "
                "or nesting (items, lines, balanced add/remove, depth, a value one side falls behind by) has no "
                f"finite model and keeps adding states. diagnose_growth(job_id, segment={list(seg)}) confirms the "
                "count on the system and names any raw field that tracks it. Leave the counting inputs out, or "
                "bound the count with start_learning(checks={'bounds': [...]}) when individual inputs determine"
                " it, or in the adapter otherwise.")
            summary += f", counting {' '.join(seg)} (chain tail {tails[-1]})"
        out["summary"] = summary
        return out

    def brief(self) -> dict[str, Any]:
        """Summarize the result or progress for routine polling.

        :return: Compact status, counters, and any actionable report.
        """
        hyps = [e["states"] for e in self.events if e["type"] == "hypothesis"]
        real = sum(row["queries"] for row in self._live_usage().values())
        progress = self.progress(real)
        out: dict[str, Any] = {"job_id": self.id, "status": self.status, "summary": progress["summary"],
                               "hypothesis_states": hyps[-1] if hyps else None,
                               "system_queries": real, "reused_from_store": self.counts["reused"],
                               "synthetic_steps": self.counts["synthetic_steps"]}
        if self.earlier:
            out["session"] = "earlier"
        if self.bounds:
            out["bounds"] = self.bounds.describe()  # the model holds within these bounds only
        if "warning" in progress:
            out["warning"] = progress["warning"]
        return out | self._extras(real, note=self.status == "running" and self.round == 0)

    def status_dict(self, *, include_phases: bool = True) -> dict[str, Any]:
        """Build the detailed learning status for clients.

        :param include_phases: Include the timing and costs of completed phases.
        :return: Parameters, progress, counters, and final report when available.
        """
        hyps = [e for e in self.events if e["type"] == "hypothesis"]
        cexs = [e for e in self.events if e["type"] == "counterexample"]
        usage = self._live_usage()
        real = sum(row["queries"] for row in usage.values())
        out = {"job_id": self.id, "status": self.status, "params": self.params,
               "round": self.round,
               "hypothesis_states": hyps[-1]["states"] if hyps else None,
               "system_queries": real, "system_steps": sum(row["steps"] for row in usage.values()),
               "system_runs_by_purpose": usage,
               "reused_from_store": self.counts["reused"],
               "synthetic_steps": self.counts["synthetic_steps"],
               "steps_skipped_after_terminal": self.counts["skipped_steps"],
               "last_counterexample": cexs[-1]["cex"] if cexs else None,
               "counterexamples_by_oracle": dict(Counter(e["oracle"] for e in cexs)),
               "checks_per_round": self._checks_per_round(),
               "progress": self.progress(real)}
        if include_phases:
            out["phases"] = [{"phase": e["phase"], "round": e["round"], "started_at": e["started_at"],
                              "ended_at": e["t"], **e["cost"]} for e in self.events if e["type"] == "phase"
                             and (e["round"] == 0 or e["round"] > self.round - CHECK_ROUNDS_SHOWN)]
        if self.stats:
            out["stats"] = self.stats
        if self.params.get("workers", 1) > 1:
            out["parallel"] = {"workers": self.workers, "requested": self.params.get("workers", 1),
                               "independence": self.independence}
        if self.earlier:
            out["session"] = "earlier"
        return out | self._extras(real, note=True)

    def _checks_per_round(self) -> dict[int, dict[str, str]]:
        """What each check did in the latest rounds.

        :return: Per round, each check's outcome and the system queries it ran.
        """
        rounds = [e for e in self.events if e["type"] == "checks"][-CHECK_ROUNDS_SHOWN:]
        return {e["round"]: {name: r["outcome"] + (f", {r['queries']} queries" if r["queries"] else "")
                             for name, r in e["ran"].items()} for e in rounds}

    def _extras(self, real: int, note: bool) -> dict[str, Any]:
        """Collect supplemental status details and refinement advice.

        :param real: Number of persisted live queries for the job.
        :param note: Whether to include the alphabet-size note.
        :return: Optional notes, report, merge candidates, and error.
        """
        out: dict[str, Any] = {"model_status": {"inspectable": self.latest_model is not None,
                                               "eligible_for_verification": self.verification_ready,
                                               "checks_completed": self.checks_completed,
                                               "oracle_comparisons": self._oracle_progress()}}
        if self.params.get("verify"):
            out["verification"] = {"source_job": self.params["verify"],
                                   "stored_evidence_only": self._stored_verification(real)}
        if note and len(self.params["alphabet"]) > FEATURE_SIZE and not self.params.get("verify"):
            out["note"] = (f"{len(self.params['alphabet'])} inputs in one job. Learning cost grows quickly with the "
                           "input alphabet; unless this question needs them all together, learn one feature at a "
                           f"time (about 4-{FEATURE_SIZE} inputs, start_learning(alphabet=[...])) and combine "
                           "features only where they interact.")
        if self.report:
            out["time_limit" if self.status == "time_limit" else "refinement_report"] = self.report
        if self.params.get("properties"):
            out["properties"] = verdicts.property_verdicts(self.params["properties"], self.violations,
                                                         self.model is not None, self.params["alphabet"])
        if self.status in ("done", "time_limit") and self.model and self.abstraction:
            merge = verdicts.merge_candidates(self.model, self.abstraction)
            if merge:
                out["merge_candidates"] = merge
        if self.status in FINISHED and self.model:
            out |= self._after_learning(out)
        if self.status == "refuted":
            out["next_tools"] = [f"start_learning(): the counterexample is stored, so learning again corrects "
                                 f"the model of {self.params['verify']}. {TARGET_CHANGED}"]
        if self.error:
            out["error"] = self.error
        return out

    def _candidate_row(self, c: dict[str, Any]) -> dict[str, Any]:
        """A candidate as the finished job lists it, with the decisions on earlier ones with the same word.

        :param c: The candidate.
        :return: Its ID, title and status, and ``same_word_as`` when it has such earlier candidates.
        """
        row = {"id": c["id"], "title": c["title"], "status": c["status"]}
        if same := self.project.candidates.same_word(c):
            row["same_word_as"] = same
        return row

    def _after_learning(self, notes: dict[str, Any]) -> dict[str, Any]:
        """What a finished model offers to look at next, from the model and the project, without queries.

        :param notes: The job's notes so far (merge candidates, property verdicts).
        :return: ``suspicious`` counts per rule, the job's ``candidates`` still to decide, the ones decided before
            (``seen_before``), and ``next_tools``.
        """
        out: dict[str, Any] = {}
        found = structure.suspicious(self.model, structure.ERROR, limit=len(self.model["inputs"]) * 2)
        rules = dict(Counter(e["rule"] for e in found["entries"]))
        if rules:
            out["suspicious"] = rules
        own = [c for c in self.project.candidates.all() if self.id in c["job_ids"]]
        mine = [c for c in own if c["status"] in (candidates.OPEN, candidates.REPRODUCED)]
        if mine:
            out["candidates"] = [self._candidate_row(c) for c in mine]
        decided = {c["id"]: decision for c in own if (decision := candidates.decision(c)) is not None}
        if decided:
            out["seen_before"] = decided  # this job found them again; they keep their decision
        tools = []
        if self.status == "not_tested":
            tools.append(f"start_learning(verify='{self.params['verify']}', oracle={{kind: 'random_w', "
                         "walks_per_state: ..., walk_len: ...}): no test of this job reached the system, so it does "
                         "not show that the model still holds. Leave seed out, and use more or longer walks")
        if rules:
            tools.append("check_model(kind='suspicious'): inputs that change the state although they answer with "
                         "an error, or act differently when repeated; each entry is a candidate to replay")
        if any(c["status"] == candidates.OPEN for c in mine):
            tools.append("run_word(candidate=...): replay the open candidates on the system")
        if any(c["status"] == candidates.REPRODUCED for c in mine):
            tools.append("record_finding(candidate_id=...): the reproduced candidates, if the specification does "
                         "not allow them")
        if "merge_candidates" in notes:
            tools.append("input_partitioning(merge=...): see merge_candidates")
        tools.append("check_model(kind='never'|'requires'|'absent_after', ...): the specification's safety rules")
        if self.abstraction and any(self.abstraction.params.get(self.abstraction.resolve(a)[0])
                                    for a in self.params["alphabet"]):
            tools.append("fuzz_values: values outside the declared parameter classes, from every state")
        if self.status == "time_limit":
            tools.append(f"start_learning(verify='{self.id}', oracle={{...}}): more tests on this model, "
                         "without learning it again")
        out["next_tools"] = tools
        return out

    def _time_limit_report(self) -> dict[str, Any]:
        """Assess how much checking the latest hypothesis received before the deadline.

        :return: Time-limit report and whether the model is likely final.
        """
        hyps = [e for e in self.events if e["type"] == "hypothesis"]
        out: dict[str, Any] = {"kind": "time_limit", "time_limit_s": self.params.get("time_limit_s"),
                               "phase": self.phase, "round": self.round,
                               "hypothesis_states": hyps[-1]["states"] if hyps else None}
        if self.phase == "diagnose":
            return out | {"likely_final": False, "note": "Time ran out while checking a growing input segment, "
                          "before equivalence testing of this hypothesis began."}
        if self.phase == "diagnose_conflict":
            return out | {"likely_final": False, "note": "Time ran out while replaying a conflict."}
        if self.phase == "properties":
            return out | {"likely_final": False, "note": "Time ran out while checking properties, before equivalence "
                          "testing of this hypothesis began."}
        tests = self._oracle_progress()
        if self.phase != "equivalence" or tests is None:
            out["likely_final"] = False
            out["note"] = ("Time ran out before equivalence testing of this hypothesis began. Raise "
                           "limits.time_limit_s, use oracle.workers, or learn a smaller feature.")
            return out
        passed = tests["passed"]
        longest = max(self._cex_tests, default=0)
        factor = self.params.get("likely_final_factor", DEFAULT_LIKELY_FINAL_FACTOR)
        least = self.params.get("likely_final_min_tests", DEFAULT_LIKELY_FINAL_MIN_TESTS)
        likely = passed >= max(factor * longest, least)
        stored = self.pipeline.stored_cex(model_from_dict(self._latest)) if likely else None
        out |= {"equivalence_tests": tests, "longest_earlier_search": longest, "likely_final": likely}
        if stored is not None:
            word, run_id = stored.word, stored.run_id
            return out | {"likely_final": False, "contradicting_run": run_id, "contradicting_word": list(word),
                          "note": f"Time ran out while checking the {out['hypothesis_states']}-state hypothesis, and "
                                  f"stored run {run_id} contradicts it. Learn again with a longer time limit."}
        out["note"] = (
            f"Time ran out while checking the {out['hypothesis_states']}-state hypothesis: it passed {passed} of "
            f"~{self._eq_planned} planned tests, and no earlier hypothesis survived more than {longest}. "
            + ("It is likely the final model: the last equivalence check, the one that finds nothing, is usually "
               "the longest. Use it (get_hypothesis, query_model, check_model all take this job), and say "
               "in your results that its equivalence check was cut short."
               if likely else
               "Too few tests to call it final: use it with care, or learn again with a longer time limit or "
               "more workers. Stored traces are reused, so a new job gets back here quickly."))
        return out
