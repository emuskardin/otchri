"""Suspected bugs: behaviour that the system showed and that may be a bug, and how the agent judged it.

A suspected bug lists the queries that show it. Each has the input mapper and output mapper version, the word, the
concrete steps
and the outputs the system gave, so it can be sent again after the project has moved on.
``otchri.analysis.confirming.confirm`` sends the word a check found and saves a suspected bug only when the system
answers as the check said.

The agent judges each one: it gives a category and a reason. One without a category is still to judge.

The same queries with the same outputs are one suspected bug. Whatever finds them again, a later experiment or another
check, adds its experiments and queries to it, and the category stays. Another word is another suspected bug, also when
it ends with the same input and output: only the agent decides that two show the same bug (``same_as``). A new one with
the word of earlier ones but other outputs, or on another input mapper version, names them in ``same_word_as``.
"""

from __future__ import annotations

import json
import threading
from typing import Any

from otchri.core.earlier_findings import read_earlier
from otchri.core.store import TraceStore

CATEGORIES = ("bug", "underspecification", "intended", "abstraction_error", "unclear")
SAVED_AS = "suspected_bugs"  # the metadata entry


def behaviour(queries: list[dict[str, Any]], effect: Any = None) -> str:
    """What makes two suspected bugs the same: everything but the class drawn for each step, the evidence, and the order
    of the queries, which only says in which order the implementations or histories were named. In `a a b` against `a b`
    either `a` can be the input that should have changed nothing, so ``suspicious_step`` says which one is meant.

    :param queries: Queries of a suspected bug.
    :param effect: That a fuzzed value is treated like another class, which is one behaviour whatever word shows it, or
        None.
    :return: A key that is equal for the same behaviour.
    """
    if effect is not None:
        return json.dumps([queries[0]["input_mapper_id"], queries[0]["output_mapper_id"], effect])
    return json.dumps(sorted(_query_key(query) for query in queries))


def _query_key(query: dict[str, Any]) -> str:
    """:return: A key that is equal for queries that ask the same and get the same answers."""
    fields = ("input_mapper_id", "output_mapper_id", "word", "outputs", "suspicious_step", "values")
    key = {field: query.get(field) for field in fields}
    key["groups"] = query.get("groups") or {}
    key["fails"] = bool(query.get("error"))
    return json.dumps(key, sort_keys=True, default=str)


def last_steps(queries: list[dict[str, Any]]) -> set[str]:
    """The last step of each query: the input and the output, on which input mapper version and with which output
    mapper.

    :param queries: Queries of a suspected bug.
    :return: One key per different last step.
    """
    keys = set()
    for query in queries:
        last_input = query["word"][-1] if query["word"] else None
        last_output = query["outputs"][-1] if query.get("outputs") else None
        keys.add(json.dumps([query.get("input_mapper_id"), query.get("output_mapper_id"), last_input, last_output]))
    return keys


def shown(bug: dict[str, Any]) -> dict[str, Any]:
    """A suspected bug as a tool shows it, without the concrete steps.

    :param bug: Saved suspected bug.
    :return: Its fields, with how often it was seen as text.
    """
    hidden = ("queries", "times_shown", "times_sent", "effect")
    hidden_in_query = ("steps", "values", "groups", "suspicious_step")
    out = {field: value for field, value in bug.items() if field not in hidden}
    if "times_sent" in bug:
        out["seen"] = seen(bug)
    out["queries"] = [{field: value for field, value in query.items() if field not in hidden_in_query}
                      for query in bug["queries"]]
    return out


def seen(bug: dict[str, Any]) -> str:
    """How often the system showed a suspected bug.

    :param bug: Saved suspected bug.
    :return: For example ``2 of 6 times``.
    """
    return f"{bug['times_shown']} of {bug['times_sent']} times"


def _note_last_time(bug: dict[str, Any], matches: bool) -> None:
    """Remember in a suspected bug whether the system did it when it was last sent."""
    if matches:
        bug.pop("not_seen_last_time", None)
    else:
        bug["not_seen_last_time"] = True


class SuspectedBugs:
    """The project's suspected bugs, kept in the store's metadata."""

    def __init__(self, store: TraceStore):
        """Open the list, and fill it from the findings and candidates of an earlier version once.

        :param store: Project trace store.
        """
        self.store = store
        self._lock = threading.RLock()  # tools run in threads, and each change reads the list before it writes it
        if store.get_meta(SAVED_AS) is None and (earlier := read_earlier(store)):
            store.set_meta(SAVED_AS, earlier)

    def all(self) -> list[dict[str, Any]]:
        """:return: Every suspected bug, oldest first. One that is the same as another has the judgment of that one."""
        found = self.store.get_meta(SAVED_AS, [])
        by_id = {bug["id"]: bug for bug in found}
        for bug in found:
            original = _followed(by_id, bug)[-1]
            if original is not bug:
                bug["category"], bug["reason"] = original["category"], original["reason"]
        return found

    def to_judge(self) -> list[str]:
        """:return: IDs of the suspected bugs without a category."""
        return [bug["id"] for bug in self.all() if bug["category"] is None]

    def get(self, bug_id: str) -> dict[str, Any]:
        """Read one suspected bug.

        :param bug_id: Suspected bug ID.
        :return: The suspected bug. Raises ValueError for an unknown ID.
        """
        for bug in self.all():
            if bug["id"] == bug_id:
                return bug
        raise ValueError(f"no suspected bug {bug_id}: project_summary(section='suspected_bugs') lists them")

    def same_word(self, bug: dict[str, Any]) -> dict[str, str]:
        """How the earlier suspected bugs with the same word were judged.

        :param bug: A suspected bug.
        :return: Category by ID, ``to judge`` for one without; empty when none shares its word.
        """
        categories = {other["id"]: other["category"] or "to judge" for other in self.all()}
        return {bug_id: categories[bug_id] for bug_id in bug.get("same_word_as", ())}

    def judged_alike(self, queries: list[dict[str, Any]]) -> dict[str, str]:
        """Find judged suspected bugs that end like some queries, after another word. That is a hint for the agent and
        no judgment: the same answer can be right after one word and wrong after another.

        :param queries: The queries.
        :return: One ID per category, to look at or to pass in ``same_as``.
        """
        ends = last_steps(queries)
        alike: dict[str, str] = {}
        for bug in self.all():
            if not bug["category"] or "same_as" in bug or not bug["queries"]:
                continue
            others = last_steps(bug["queries"])
            if others <= ends or ends <= others:
                alike.setdefault(bug["category"], bug["id"])
        return alike

    def known(self, asked: list[tuple[list[dict[str, Any]], list[str]]]) -> list[dict[str, Any] | None]:
        """Find the suspected bugs kept for behaviours, and add the experiments that found them again.

        :param asked: Per behaviour the queries that would show it, whose concrete steps do not matter, and the
            experiments whose models predict it.
        :return: Per behaviour its suspected bug, or None when it is new.
        """
        with self._lock:
            found = self.all()
            by_behaviour = {behaviour(bug["queries"], bug.get("effect")): bug for bug in found}
            bugs = [by_behaviour.get(behaviour(queries)) for queries, _ in asked]
            changed = False
            for bug, (_, experiment_ids) in zip(bugs, asked, strict=True):
                if bug is not None and not set(experiment_ids) <= set(bug["experiment_ids"]):
                    self._extend(bug, experiment_ids, [], 0, 0)
                    changed = True
            if changed:
                self.store.set_meta(SAVED_AS, found)
        return bugs

    def add(self, source: str, title: str, queries: list[dict[str, Any]], *, experiment_ids: list[str],
            query_ids: list[int], times_shown: int = 1, times_sent: int = 1, effect: Any = None) -> dict[str, Any]:
        """Save behaviour the system showed, or add the evidence to the suspected bug kept for it.

        :param source: What found it, such as ``never``, ``comparison`` or ``fuzz``.
        :param title: One line saying what it shows.
        :param queries: The queries that show it, with their concrete steps.
        :param experiment_ids: Experiments it comes from.
        :param query_ids: Stored queries that showed it.
        :param times_shown: How often the system showed it.
        :param times_sent: How often it was sent.
        :param effect: That a fuzzed value is treated like another class: the queries are then one example of it.
        :return: The suspected bug.
        """
        key = behaviour(queries, effect)
        with self._lock:
            found = self.all()
            bug = next((bug for bug in found if behaviour(bug["queries"], bug.get("effect")) == key), None)
            if bug is None:
                bug = _new_bug(found, source, title, queries, effect)
                found.append(bug)
            if set(query_ids) <= set(bug["query_ids"]):  # the same stored queries are no new evidence
                times_shown = times_sent = 0
            self._extend(bug, experiment_ids, query_ids, times_shown, times_sent)
            if times_shown:
                _note_last_time(bug, True)
            self.store.set_meta(SAVED_AS, found)
            self.store.log_event("suspected_bug", bug)
        return bug

    def sent_again(self, sent: dict[str, Any], query_ids: list[int], matches: bool) -> dict[str, Any]:
        """Count one more time that a suspected bug was sent.

        :param sent: The suspected bug, with the concrete steps that were sent.
        :param query_ids: The queries it was sent with.
        :param matches: Whether the system showed it again.
        :return: The updated suspected bug.
        """
        with self._lock:
            found = self.all()
            bug = next(bug for bug in found if bug["id"] == sent["id"])
            bug["queries"] = sent["queries"]
            self._extend(bug, [], query_ids if matches else [], int(matches), 1)
            _note_last_time(bug, matches)
            self.store.set_meta(SAVED_AS, found)
        return bug

    @staticmethod
    def _extend(bug: dict[str, Any], experiment_ids: list[str], query_ids: list[int], times_shown: int,
                times_sent: int) -> None:
        """Add evidence to a suspected bug in place."""
        bug["experiment_ids"] = list(dict.fromkeys([*bug["experiment_ids"], *experiment_ids]))
        bug["query_ids"] = list(dict.fromkeys([*bug["query_ids"], *query_ids]))
        if times_sent:
            bug["times_shown"] = bug.get("times_shown", 0) + times_shown
            bug["times_sent"] = bug.get("times_sent", 0) + times_sent

    def check_judgment(self, bug_ids: list[str], category: str | None, reason: str, same_as: str | None) -> None:
        """Refuse a judgment that cannot be saved.

        :param bug_ids: Suspected bugs to judge.
        :param category: One of CATEGORIES, or None with ``same_as``.
        :param reason: Why.
        :param same_as: Judged suspected bug that shows the same bug, or None.
        :return: None. Raises ValueError saying what is wrong.
        """
        for bug_id in bug_ids:
            self.get(bug_id)
        if same_as is None:
            if category not in CATEGORIES:
                raise ValueError(f"category must be one of {', '.join(CATEGORIES)}")
            if not reason.strip():
                raise ValueError("reason is empty: say which requirement, document or observation decides it")
        elif category is not None:
            raise ValueError("give category or same_as, not both: with same_as the category is that one's")
        elif self.get(same_as)["category"] is None:
            raise ValueError(f"{same_as} has no category yet: judge it first")
        else:
            by_id = {bug["id"]: bug for bug in self.all()}
            for bug in _followed(by_id, by_id[same_as]):
                if bug["id"] in bug_ids:  # it would follow itself, and no judgment would be found
                    follows = "" if bug["id"] == same_as else f", and {same_as} follows its judgment"
                    raise ValueError(f"{bug['id']} cannot be the same as itself{follows}: give {bug['id']} a category")

    def judge(self, bug_ids: list[str], category: str | None, reason: str = "", *, title: str | None = None,
              same_as: str | None = None) -> list[dict[str, Any]]:
        """Give suspected bugs a category and a reason; judging again replaces both.

        :param bug_ids: Suspected bugs to judge.
        :param category: One of CATEGORIES, or None with ``same_as``.
        :param reason: Why.
        :param title: New title, or None to keep it.
        :param same_as: Judged suspected bug that shows the same bug: these follow its judgment from now on.
        :return: The judged suspected bugs.
        """
        with self._lock:
            self.check_judgment(bug_ids, category, reason, same_as)
            found = self.all()
            for bug in found:
                if bug["id"] not in bug_ids:
                    continue
                if same_as is not None:
                    bug["same_as"] = same_as
                else:
                    bug["category"], bug["reason"] = category, reason
                    bug.pop("same_as", None)
                bug["title"] = title or bug["title"]
            self.store.set_meta(SAVED_AS, found)
            self.store.log_event("judged", {"ids": bug_ids, "category": category, "reason": reason, "same_as": same_as})
            return [bug for bug in self.all() if bug["id"] in bug_ids]


def _new_bug(found: list[dict[str, Any]], source: str, title: str, queries: list[dict[str, Any]],
             effect: Any) -> dict[str, Any]:
    """Make a suspected bug that has no evidence yet.

    :param found: The ones there are.
    :param source: What found it.
    :param title: One line saying what it shows.
    :param queries: The queries that show it.
    :param effect: See ``SuspectedBugs.add``.
    :return: The suspected bug, with the next free ID, naming the earlier ones with the same words.
    """
    highest = max((int(bug["id"][1:]) for bug in found), default=0)
    same_words = [bug["id"] for bug in found if _words(bug["queries"]) == _words(queries)]
    new = {"id": f"b{highest + 1}", "title": title, "source": source, "category": None}
    if same_words:
        new["same_word_as"] = same_words
    new |= {"queries": queries, "experiment_ids": [], "query_ids": [], "times_shown": 0, "times_sent": 0}
    if effect is not None:
        new["effect"] = effect
    return new


def _words(queries: list[dict[str, Any]]) -> list[list[str]]:
    """:return: The words of queries, in an order that does not depend on theirs."""
    return sorted(query["word"] for query in queries)


def _followed(by_id: dict[str, dict[str, Any]], bug: dict[str, Any]) -> list[dict[str, Any]]:
    """The suspected bugs whose judgment one follows: itself, the one it is the same as, the one that is the same as,
    and so on.

    :param by_id: Every suspected bug by ID.
    :param bug: One of them.
    :return: These, with the one whose judgment counts last.
    """
    followed = [bug]
    while "same_as" in followed[-1]:
        followed.append(by_id[followed[-1]["same_as"]])
    return followed
