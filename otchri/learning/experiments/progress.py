"""What a learning experiment reports about itself: progress while it runs, and its status and notes when it ends."""

from __future__ import annotations

import logging
import time
from collections import Counter
from collections.abc import Callable
from typing import Any

from aalpy.automata import MealyMachine

from otchri.analysis import structure
from otchri.analysis.model import model_from_dict
from otchri.core.project.project import TARGET_CHANGED
from otchri.learning.checks import hypothesis, verdicts
from otchri.learning.experiments.record import FINISHED, ExperimentRecord
from otchri.learning.growth import growth

FEATURE_SIZE = 8  # more inputs than this in one experiment: suggest learning one feature at a time
DEFAULT_LIKELY_FINAL_FACTOR = 2  # a hypothesis that passed this many times more tests than any earlier check...
DEFAULT_LIKELY_FINAL_MIN_TESTS = 20  # ...and at least this many, is reported as likely final when time runs out
CHECK_ROUNDS_SHOWN = 5  # verbose experiment_status: the checks of this many latest learning rounds
log = logging.getLogger("otchri")
PHASE_SUMMARIES = {"abstraction_check": "checking that the stored traces fit the abstraction",
                   "worker_isolation": "setting up workers and checking isolation",
                   "hypothesis": "inspecting the current hypothesis",
                   "diagnose": "checking a growing input segment on the system",
                   "properties": "checking the properties of the finished model",
                   "stored_traces": "comparing the finished model with the stored traces",
                   "diagnose_conflict": "diagnosing conflicting observations"}


def _growth_warning(segment: list[str], tails: list[int], rounds: int) -> str:
    """Warn that the model counts an input segment.

    :param segment: The segment.
    :param tails: Its pump chain tails in the last hypotheses.
    :param rounds: How many hypotheses in a row it grew in.
    :return: The warning, with what to do.
    """
    return (f"Repeating {segment} reached more new states in each of the last {rounds} "
            f"hypotheses (chain tails {tails}): the model is counting it. Learning assumes the system, as your"
            " abstraction shows it, is finite-state (regular). Behaviour that depends on an unbounded count "
            "or nesting (items, lines, balanced add/remove, depth, a value one side falls behind by) has no "
            f"finite model and keeps adding states. diagnose_growth(experiment_id, segment={segment}) confirms "
            "the count on the system and names any raw field that tracks it. Leave the counting inputs out, or "
            "bound the count with start_learning(checks={'bounds': [...]}) when individual inputs determine"
            " it, or in the input mapper otherwise.")


def duration(seconds: float) -> str:
    """Format a duration for a learning progress message.

    :param seconds: Elapsed seconds.
    :return: Whole seconds, with a minute component when needed.
    """
    m, s = divmod(int(seconds), 60)
    return f"{m}m{s:02d}s" if m else f"{s}s"


def event_cause(event: dict[str, Any]) -> str:
    """Extract a short reason for an experiment event.

    :param event: Event that may contain a refinement report.
    :return: Parenthesized reason, or an empty string.
    """
    report = event.get("report")
    return f" ({report.get('kind')}: {report.get('cause', '')})" if isinstance(report, dict) else ""


class ExperimentProgress(ExperimentRecord):
    """Progress, status and notes of a ``Experiment``, from its events and counters."""

    def _emit(self, event: dict[str, Any]) -> None:
        """Save a learning event, and log it with the progress it makes.

        :param event: Event payload before its timestamp and counters are added.
        :return: None.
        """
        super()._emit(event)
        kind = event["type"]
        if kind == "hypothesis":
            log.info("%s %s", self.id, self.progress(self._recorded_queries())["summary"])
        elif kind == "counterexample":
            log.info("%s round %d: counterexample from %s", self.id, self.round, event["oracle"])
        else:
            log.info("%s %s %s%s", self.id, kind, event.get("states", ""), event_cause(event))

    @property
    def verification_ready(self) -> bool:
        """Whether the experiment offers a saved model that can be used as a verification source."""
        return self.status in FINISHED and self.model is not None

    @property
    def checks_completed(self) -> bool:
        """Whether the experiment's model passed every configured check; any other model is provisional."""
        return self.status in ("done", "verified", "not_tested")

    def provisional(self) -> dict[str, Any] | None:
        """Describe the experiment's model for a tool that reads it, when the experiment did not finish its checks.

        :return: Experiment ID, status and, after a time limit, ``likely_final``; None when the checks completed.
        """
        if self.checks_completed:
            return None
        mark: dict[str, Any] = {"experiment_id": self.id, "status": self.status}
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
        """Identify a model that a verify experiment checked against stored evidence without live queries."""
        return (self._eq_base is not None and (self.status == "not_tested" or self.status == "verified" and real == 0)
                and any(e.get("seeded_traces", 0) for e in self.events))

    def _live_usage(self) -> dict[str, dict[str, int]]:
        """Report attributed usage, preserving any additional totals saved by an older experiment."""
        _, usage = self.project.store.experiment_query_usage(self.id)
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
        hypotheses = [event for event in self.events if event["type"] == "hypothesis"]
        states = [event["states"] for event in hypotheses]
        elapsed = (self.ended_at or time.time()) - self.started_at
        if real is None:
            real = sum(row["queries"] for row in self._live_usage().values())
        out: dict[str, Any] = {"phase": self.phase, "learning_round": self.round, "elapsed_s": round(elapsed),
                               "queries_per_s": round(real / elapsed, 1) if elapsed else 0.0,
                               "states_per_learning_round": states[-12:]}
        if self.status != "running":
            out["phase"] = self.status
        elif self.phase == "equivalence" and states:
            out["equivalence_tests"] = {"done": self._oracle_progress()["completed"], "planned": self._eq_planned}
        summary = [self._activity(states, real, out.get("equivalence_tests")),
                   f"{real} live quer{'y' if real == 1 else 'ies'} ({out['queries_per_s']}/s)"]
        if self.counts["reused"]:
            summary.append(f"{self.counts['reused']} answered by stored traces")
        summary.append(duration(elapsed))
        if self.workers > 1:
            out["workers"] = self.workers
            summary.append(f"{self.workers} workers")
        if self.violations:
            summary.append(self._violations_line())
        limit = self.params.get("time_limit_s")
        if limit and self.status == "running":
            out["time_left_s"] = max(0, round(limit - elapsed))
            summary.append(f"{duration(out['time_left_s'])} left")
        if not self.params.get("stop_on_counter", True):  # otherwise the growth check looks at it
            rounds = self.params.get("counter_rounds", hypothesis.DEFAULT_COUNTER_ROUNDS)
            pumps = [{tuple(chain["segment"]): chain["tail"] for chain in event.get("pumps", ())}
                     for event in hypotheses]
            counting = growth.counting(pumps, rounds)
            if counting:
                segment, tails = counting[0]
                out["growth"] = {"segment": list(segment), "chain_tails": tails}
                out["warning"] = _growth_warning(list(segment), tails, rounds)
                summary.append(f"counting {' '.join(segment)} (chain tail {tails[-1]})")
        out["summary"] = ", ".join(summary)
        return out

    def _activity(self, states: list[int], real: int, tests: dict[str, int] | None) -> str:
        """Say what the experiment is doing, or how it ended.

        :param states: Number of states of each hypothesis so far.
        :param real: Live queries so far.
        :param tests: Equivalence tests done and planned, while they run.
        :return: The first part of the progress summary.
        """
        if self.status != "running":
            text = (f"{self.status}: {states[-1] if states else 0} states after {self.round} "
                    f"learning round{'' if self.round == 1 else 's'}")
            if self._stored_verification(real):
                text += ", checked with stored evidence"
            elif self.status == "done" and not real:
                text += ", from stored traces only"
            return text
        if tests:
            return (f"learning round {self.round}: checking the {states[-1]}-state hypothesis, test {tests['done']} of "
                    f"~{tests['planned']}")
        if self.phase == "membership" and self.round:
            return f"learning round {self.round + 1}: refining the hypothesis after a counterexample"
        if self.phase in ("hypothesis", "diagnose", "properties", "stored_traces"):
            return f"learning round {self.round}: {PHASE_SUMMARIES[self.phase]}"
        if self.phase in PHASE_SUMMARIES:
            return PHASE_SUMMARIES[self.phase]
        if self.phase != "membership" and self.params.get("verify"):
            return f"loading the model of {self.params['verify']}"
        return "building the first hypothesis"

    def _violations_line(self) -> str:
        """:return: How many violations of its properties the experiment has confirmed."""
        violated = len(self.violations)
        text = f"{violated} property violation{'s' if violated > 1 else ''} confirmed"
        if self.status == "verified":
            text += " (the model matches the system; the system breaks the property)"
        return text

    def brief(self) -> dict[str, Any]:
        """Summarize the result or progress for routine polling.

        :return: Compact status, counters, and any actionable report.
        """
        hyps = [e["states"] for e in self.events if e["type"] == "hypothesis"]
        real = sum(row["queries"] for row in self._live_usage().values())
        progress = self.progress(real)
        out: dict[str, Any] = {"experiment_id": self.id, "status": self.status, "summary": progress["summary"],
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
        out = {"experiment_id": self.id, "status": self.status, "params": self.params,
               "learning_round": self.round,
               "hypothesis_states": hyps[-1]["states"] if hyps else None,
               "system_queries": real, "system_steps": sum(row["steps"] for row in usage.values()),
               "system_queries_by_purpose": usage,
               "reused_from_store": self.counts["reused"],
               "synthetic_steps": self.counts["synthetic_steps"],
               "steps_skipped_after_terminal": self.counts["skipped_steps"],
               "last_counterexample": cexs[-1]["cex"] if cexs else None,
               "counterexamples_by_oracle": dict(Counter(e["oracle"] for e in cexs)),
               "checks_per_learning_round": self._checks_per_learning_round(),
               "progress": self.progress(real)}
        if include_phases:
            out["phases"] = self._latest_phases()
        if self.stats:
            out["stats"] = self.stats
        if self.params.get("workers", 1) > 1:
            out["parallel"] = {"workers": self.workers, "requested": self.params.get("workers", 1),
                               "independence": self.independence}
        if self.earlier:
            out["session"] = "earlier"
        return out | self._extras(real, note=True)

    def _latest_phases(self) -> list[dict[str, Any]]:
        """:return: Timing and costs of the phases before learning and of the latest learning rounds."""
        phases = []
        for event in self.events:
            if event["type"] != "phase" or 0 < event["round"] <= self.round - CHECK_ROUNDS_SHOWN:
                continue
            phases.append({"phase": event["phase"], "learning_round": event["round"],
                           "started_at": event["started_at"], "ended_at": event["t"], **event["cost"]})
        return phases

    def _checks_per_learning_round(self) -> dict[int, dict[str, str]]:
        """What each check did in the latest learning rounds.

        :return: Per learning round, each check's outcome and the system queries it ran.
        """
        rounds = [e for e in self.events if e["type"] == "checks"][-CHECK_ROUNDS_SHOWN:]
        return {e["round"]: {name: r["outcome"] + (f", {r['queries']} queries" if r["queries"] else "")
                             for name, r in e["ran"].items()} for e in rounds}

    def _extras(self, real: int, note: bool) -> dict[str, Any]:
        """Collect supplemental status details and refinement advice.

        :param real: Number of persisted live queries for the experiment.
        :param note: Whether to include the alphabet-size note.
        :return: Optional notes, report, merge candidates, and error.
        """
        out: dict[str, Any] = {"model_status": {"inspectable": self.latest_model is not None,
                                               "eligible_for_verification": self.verification_ready,
                                               "checks_completed": self.checks_completed,
                                               "oracle_comparisons": self._oracle_progress()}}
        if self.params.get("verify"):
            out["verification"] = {"source_experiment": self.params["verify"],
                                   "stored_evidence_only": self._stored_verification(real)}
        elif self.status == "done" and not real:
            out["stored_evidence_only"] = True
        if note and len(self.params["alphabet"]) > FEATURE_SIZE and not self.params.get("verify"):
            out["note"] = (f"{len(self.params['alphabet'])} inputs in one experiment. Learning cost grows quickly "
                           "with the "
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
            loaded = self.params["input_mapper_id"] == self.project.input_mapper_id
            first = "" if loaded else f"{self.project.call_to_load(self.params['input_mapper_id'])}, then "
            out["next_tools"] = [f"{first}start_learning(): the counterexample is stored, so learning again corrects "
                                 f"the model of {self.params['verify']}. {TARGET_CHANGED}"]
        if self.error:
            out["error"] = self.error
        return out

    def _after_learning(self, notes: dict[str, Any]) -> dict[str, Any]:
        """What a finished model offers to look at next, from the model and the project, without queries.

        :param notes: The experiment's notes so far (merge candidates, property verdicts, stored evidence only).
        :return: ``suspicious`` counts of states per rule, how many of the experiment's ``suspected_bugs`` have each
            category or none (``to_judge``), and ``next_tools``.
        """
        out: dict[str, Any] = {}
        rules: Counter[str] = Counter()
        for entry in structure.suspicious(self.model)["entries"]:
            rules[entry["rule"]] += entry["states"]
        if rules:
            out["suspicious"] = dict(rules)
        own = Counter(bug["category"] or "to_judge" for bug in self.project.suspected_bugs.all()
                      if self.id in bug["experiment_ids"])
        if own:
            out["suspected_bugs"] = dict(own)
        tools = []
        if self.status == "not_tested":
            tools.append(f"start_learning(verify='{self.params['verify']}', oracle={{kind: 'random_w', "
                         "walks_per_state: ..., walk_len: ...}): no test of this experiment reached the system, so it "
                         "does not show that the model still holds. Leave seed out, and use more or longer walks")
        if self.status in ("done", "time_limit"):
            reason = "a state the model misses hides bugs"
            if notes.get("stored_evidence_only"):
                reason = ("no query of this experiment reached the system, so the model and its violations are as old "
                          "as the stored traces")
            tools.append(f"start_learning(verify='{self.id}', oracle={{...}}): {reason}")
        if own["to_judge"]:
            tools.append("project_summary(section='suspected_bugs', category='to_judge'), then "
                         "judge_suspected_bug(suspected_bug=..., category=..., reason=...)")
        if rules:
            tools.append("check_model(kind='suspicious'): errors that change the state, and repeats that differ")
        if "merge_candidates" in notes:
            tools.append("input_partitioning(merge=...): see merge_candidates")
        tools.append("check_model(kind='never'|'requires'|'absent_after', ...): the specification's safety rules")
        tools.append("compare_models(experiment_ids=[...]): with other implementations")
        if self.abstraction and any(self.abstraction.params.get(self.abstraction.resolve(a)[0])
                                    for a in self.params["alphabet"]):
            tools.append("fuzz_values: values outside the declared parameter classes, from every state")
        out["next_tools"] = tools
        return out

    def _time_limit_report(self, refute: Callable[[MealyMachine], tuple[tuple, int] | None] | None) -> dict[str, Any]:
        """Assess how much checking the latest hypothesis received before the deadline.

        :param refute: Finds a stored trace that contradicts a model. None before learning has started.
        :return: Time-limit report and whether the model is likely final.
        """
        hyps = [e for e in self.events if e["type"] == "hypothesis"]
        out: dict[str, Any] = {"kind": "time_limit", "time_limit_s": self.params.get("time_limit_s"),
                               "phase": self.phase, "learning_round": self.round,
                               "hypothesis_states": hyps[-1]["states"] if hyps else None}
        if self.phase == "diagnose":
            return out | {"likely_final": False, "note": "Time ran out while checking a growing input segment, "
                          "before equivalence testing of this hypothesis began."}
        if self.phase == "diagnose_conflict":
            return out | {"likely_final": False, "note": "Time ran out while replaying a conflict."}
        tests = self._oracle_progress()
        if self.phase not in ("equivalence", "properties") or tests is None:
            out["likely_final"] = False
            out["note"] = ("Time ran out before equivalence testing of this hypothesis began. Raise "
                           "limits.time_limit_s, use oracle.workers, or learn a smaller feature.")
            return out
        passed = tests["passed"]
        longest = max(self._cex_tests, default=0)
        factor = self.params.get("likely_final_factor", DEFAULT_LIKELY_FINAL_FACTOR)
        least = self.params.get("likely_final_min_tests", DEFAULT_LIKELY_FINAL_MIN_TESTS)
        tested = self.phase == "properties"  # these are checked once every equivalence test has passed
        likely = tested or passed >= max(factor * longest, least)
        # parallel tests that the limit cut off were run and stored, but not compared
        stored = refute(model_from_dict(self._latest)) if likely else None
        out |= {"equivalence_tests": tests, "longest_earlier_search": longest, "likely_final": likely}
        if stored is not None:
            word, query_id = stored
            return out | {"likely_final": False, "contradicting_query": query_id, "contradicting_word": list(word),
                          "note": f"Time ran out while checking the {out['hypothesis_states']}-state hypothesis, and "
                                  f"stored query {query_id} contradicts it. Learn again with a longer time limit."}
        if tested:
            return out | {"note": f"Time ran out while checking the properties of the {out['hypothesis_states']}-state "
                                  "model, after it had passed every equivalence test."}
        out["note"] = (
            f"Time ran out while checking the {out['hypothesis_states']}-state hypothesis: it passed {passed} of "
            f"~{self._eq_planned} planned tests, and no earlier hypothesis survived more than {longest}. "
            + ("It is likely the final model: the last equivalence check, the one that finds nothing, is usually "
               "the longest. Use it (get_hypothesis, query_model, check_model all take this experiment), and say "
               "in your results that its equivalence check was cut short."
               if likely else
               "Too few tests to call it final: use it with care, or learn again with a longer time limit or "
               "more workers. Stored traces are reused, so a new experiment gets back here quickly."))
        return out
