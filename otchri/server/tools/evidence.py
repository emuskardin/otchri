"""Tools on the evidence and the project: run a word, read stored queries and observations, judge suspected bugs, the
project summary and the budget."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any, Literal

from otchri.analysis.confirming.observed import from_query
from otchri.analysis.confirming.sending import send_again, spelled
from otchri.core.project.project import TARGET_CHANGED
from otchri.core.suspected_bugs import shown
from otchri.input_mapper.host import WorkerError, WorkerTimeout
from otchri.learning.experiments.experiment import Experiment
from otchri.server.context import DEFAULT_RAW_LIMIT, RawLimit, Tools, clip, label


def input_mappers_by_label(versions: list[dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Name each input mapper by its file and configuration, with its latest version.

    :param versions: Stored input mapper versions, oldest first.
    :return: The latest version of each by its label, and the label of every version by ID.
    """
    origins: dict[str, set[str]] = {}  # the paths that share a file name
    for version in versions:
        origins.setdefault(_file_name(version), set()).add(version["origin"])
    labels: dict[str, str] = {}
    latest: dict[str, dict[str, Any]] = {}
    for version in versions:
        name = label(version["origin"], version["config"], full=len(origins[_file_name(version)]) > 1)
        labels[version["id"]] = name
        earlier = latest.get(name, {"versions": 0})
        latest[name] = {"versions": earlier["versions"] + 1, "id": version["id"], "traces": version["traces"]}
        if version["current"]:
            latest[name]["current"] = True
    return latest, labels


def _file_name(version: dict[str, Any]) -> str:
    """:return: Name of the file an input mapper version was loaded from."""
    return Path(version["origin"]).name if version["origin"] else "?"


def experiment_line(experiment: Experiment, labels: dict[str, str]) -> str:
    """Describe an experiment in one line.

    :param experiment: The experiment.
    :param labels: Input mapper labels by version ID.
    :return: Its ID, status, size, input mapper and inputs.
    """
    model, aid = experiment.latest_model, experiment.params["input_mapper_id"]
    size = f"{len(model['states'])} states" if model else "no model"
    line = (f"{experiment.id} {experiment.status}, {size} | {labels.get(aid, aid)} | "
            f"{','.join(experiment.params['alphabet'])}")
    return f"{line} | earlier session" if experiment.earlier else line


def bug_lines(suspected_bugs: list[dict[str, Any]]) -> list[str]:
    """List the bugs, with the places of one bug, which share its title, in one line.

    :param suspected_bugs: All suspected bugs.
    :return: IDs and title per bug.
    """
    places: dict[str, list[str]] = {}
    for bug in suspected_bugs:
        if bug["category"] == "bug" and "same_as" not in bug:
            places.setdefault(bug["title"], []).append(bug["id"])
    return [f"{', '.join(ids)}: {title}" for title, ids in places.items()]


def register(t: Tools) -> None:
    """Register the evidence and project tools.

    :param t: Shared tool context.
    :return: None.
    """
    project, experiments = t.project, t.experiments

    @t.tool(
        "Run abstract or concrete inputs from reset and store the trace. An abstract input (`edit`, or "
        "`edit[group]` after input_partitioning) picks one of its parameter classes at random on each call; a "
        "concrete input `edit(text=short, rev=old)` fixes them, and a parameter left out takes its first class. "
        "Returns mapped outputs, or raw "
        "observations with `raw=true` or before an output mapper is loaded. `raw_limit=null` shows full observations. "
        "`suspected_bug` instead sends a suspected bug again, for example after a fix: each of its queries with "
        "the same concrete inputs, input mapper and output mapper as before. `matches` says whether the "
        "system did it this "
        "time (null: a query failed, which says nothing), `seen` how often in all; its category stays. "
        "`raw=true` adds the raw observations.",
        target=True,
    )
    def query_sul(
        inputs: list[str] | None = None,
        raw: bool = False,
        raw_limit: RawLimit = DEFAULT_RAW_LIMIT,
        suspected_bug: str | None = None,
    ) -> dict[str, Any]:
        """Execute a word and store its concrete trace, or send a suspected bug again.

        :param inputs: Abstract inputs (a class drawn at random) or concrete spellings ``action(param=class)``.
        :param raw: Return raw observations instead of symbols.
        :param raw_limit: Preview characters per raw observation, or None for the full value.
        :param suspected_bug: Suspected bug to send again instead of a word.
        :return: The query ID, outcome, and observations; for a suspected bug, whether the system showed it.
        """
        if (inputs is None) == (suspected_bug is None):
            raise ValueError("give exactly one of inputs or suspected_bug")
        if suspected_bug is not None:
            res = send_again(project, suspected_bug)
            for query in res["queries"]:
                raws = query.pop("raw")
                if raw:
                    query["raw"] = [clip(observation, raw_limit) for observation in raws]
            if res["matches"] is None:
                res["next"] = ("The query failed before it could show it. That says nothing about the suspected bug "
                               "and is not counted in `seen`. Remove the reason in `error` and send it again.")
            elif not res["matches"]:
                res["next"] = ("The system did not do it this time. Send it again: a rare race can come back, a bug "
                               f"that was fixed does not. {TARGET_CHANGED}")
            elif res["category"] is None:
                res["next"] = "The system does this: compare it with the specification and call judge_suspected_bug."
            return res
        res = project.query_sul(inputs)
        if project.output_mapper_id and not raw:
            try:
                outputs = project.map_raws([step["raw"] for step in res["steps"]])
            except (WorkerError, WorkerTimeout):  # the output mapper fails on this observation: show it raw
                outputs = None
            if outputs is not None and len(outputs) == len(res["steps"]):
                for step, out in zip(res["steps"], outputs, strict=True):
                    del step["raw"]
                    step["output"] = out
                return res
        for step in res["steps"]:
            step["raw"] = clip(step["raw"], raw_limit)
        return res

    @t.tool("Stored queries. With `query_id`: that query, always with its raw observations and any error message "
            "(`raw_limit` caps the characters per observation, null: all). Without: the most recent queries, newest "
            "first, by default only the current input mapper's.")
    def queries(query_id: int | None = None, limit: int = 20, current_input_mapper_only: bool = True,
                raw_limit: RawLimit = DEFAULT_RAW_LIMIT) -> dict[str, Any]:
        """Read one stored query, or list recent ones.

        :param query_id: Query to read, or None to list.
        :param limit: Maximum queries to list.
        :param current_input_mapper_only: List only the current input mapper's queries.
        :param raw_limit: Preview characters per raw observation, or None for the full value.
        :return: The query with its observations, or ``{"queries": [...]}``.
        """
        if query_id is None:
            return {
                "queries": project.store.list_queries(
                    project.input_mapper_id if current_input_mapper_only else None, limit
                )
            }
        query = project.store.query(query_id)
        if query is None:
            raise ValueError(f"no query {query_id}")
        for step in query["steps"]:
            step["raw"] = clip(step["raw"], raw_limit)
        return query

    @t.tool("Stored traces as seen through the current output mapper: distinct outputs (the `top` most frequent, null: "
            "all; each with the number of steps, not traces, that gave it), symbols per input, conflicts, terminal "
            "violations.")
    def observations(top: int | None = 30) -> dict[str, Any]:
        """Summarize evidence under the current abstraction.

        :param top: Most output symbols to list, or None for all.
        :return: Output, conflict, and terminal-violation counts and examples.
        """
        return project.view().summary(top=top, terminal=project.terminal_outputs())

    @t.tool("Set budget limits (max_queries, max_steps, max_wall_s). A limit you leave out stays as it is; null "
            "removes it. Returns usage, limits and what remains.")
    def set_budget(max_queries: int | Literal["keep"] | None = "keep", max_steps: int | Literal["keep"] | None = "keep",
                   max_wall_s: float | Literal["keep"] | None = "keep") -> dict[str, Any]:
        """Update the project's execution limits.

        :param max_queries: Maximum reset queries, None to remove the limit, or ``keep``.
        :param max_steps: Maximum dispatched steps, None to remove the limit, or ``keep``.
        :param max_wall_s: Maximum cumulative run time, None to remove the limit, or ``keep``.
        :return: Current usage, limits, and remaining budget.
        """
        given = {"max_queries": max_queries, "max_steps": max_steps, "max_wall_s": max_wall_s}
        return project.budget.set(**{k: v for k, v in given.items() if v != "keep"})

    @t.tool(
        "Say what suspected bugs are, after comparing them with the specification. `category`: `bug` (the "
        "specification forbids it), `underspecification` (the specification does not say what should happen, or "
        "can be read both ways), `intended` (the specification allows it), `abstraction_error` (the system is "
        "right, and the input mapper or output mapper makes it look wrong: fix that and learn again), "
        "`unclear` (you cannot "
        "tell). "
        "`reason` names the requirement or observation that decides it; for `unclear`, what is missing. "
        "`suspected_bug` is one ID, or a list with the same reason: list only words you have looked at. For the "
        "same bug after another word, or found again by another check or a finer model, give `same_as='b5'` "
        "instead of a category: it then follows the judgment of b5. `title` renames it. Judging again replaces "
        "category and reason. To add a bug you found yourself, give the "
        "`query_id` of the query that shows it instead of `suspected_bug`. `to_judge` in the result counts what "
        "is left."
    )
    def judge_suspected_bug(
        suspected_bug: str | list[str] | None = None,
        category: str | None = None,
        reason: str = "",
        same_as: str | None = None,
        title: str | None = None,
        query_id: int | None = None,
    ) -> dict[str, Any]:
        """Give suspected bugs a category, or add one from a stored query.

        :param suspected_bug: Suspected bug to judge, or several.
        :param category: bug, underspecification, intended, abstraction_error or unclear.
        :param reason: What decides it.
        :param same_as: Judged suspected bug that shows the same bug, instead of a category.
        :param title: New title.
        :param query_id: Stored query that shows a bug the agent found, instead of ``suspected_bug``.
        :return: The IDs of the judged suspected bugs, their category, and how many are left to judge.
        """
        if (suspected_bug is None) == (query_id is None) or suspected_bug == []:
            raise ValueError("give exactly one of suspected_bug or query_id")
        bugs = project.suspected_bugs
        ids = [suspected_bug] if isinstance(suspected_bug, str) else suspected_bug or []
        if query_id is not None:
            query = from_query(project, query_id)
            (known,) = bugs.known([([query], [])])
            bugs.check_judgment([known["id"]] if known else [], category, reason, same_as)  # before anything is saved
            ids = [bugs.add("by hand", " ".join(spelled(query)), [query], experiment_ids=[],
                            query_ids=[query_id])["id"]]
        judged = bugs.judge(ids, category, reason, title=title, same_as=same_as)
        return {"judged": [bug["id"] for bug in judged], "category": judged[0]["category"],
                "to_judge": len(bugs.to_judge())}

    def input_mapper_rows() -> list[dict[str, Any]]:
        """Every input mapper version with its usable traces."""
        return project.input_mappers()

    def experiment_rows() -> list[dict[str, Any]]:
        """Every learning experiment, earlier sessions' included."""
        out = []
        for j in experiments.experiments.values():
            m = j.latest_model
            row = {"experiment_id": j.id, "status": j.status, "input_mapper_id": j.params["input_mapper_id"],
                   "output_mapper_id": j.params["output_mapper_id"], "alphabet": j.params["alphabet"],
                   "states": len(m["states"]) if m else None}
            if j.earlier:
                row["session"] = "earlier"
            out.append(row)
        return out

    def overview() -> dict[str, Any]:
        """The short project summary: latest version per input mapper, output mapper, inputs, experiments, bugs,
        budget used."""
        latest, labels = input_mappers_by_label(project.input_mappers())
        mid = project.output_mapper_id
        out: dict[str, Any] = {
            "input_mappers": latest, "current_input_mapper": project.input_mapper_id,
            "output_mapper": {"id": mid, "path": project.store.output_mapper_origin(mid)} if mid else None,
            "inputs": sorted(project.inputs()) if project.input_mapper_id else [],
            "scenarios": len(project.store.get_meta("scenarios", [])),
            "experiments": [experiment_line(experiment, labels) for experiment in experiments.experiments.values()],
            "budget_used": project.store.counts()}
        suspected_bugs = project.suspected_bugs.all()
        if suspected_bugs:
            out["suspected_bugs"] = Counter(bug["category"] or "to_judge" for bug in suspected_bugs)
            out["bugs"] = bug_lines(suspected_bugs)
        running = [one.id for one in (*experiments.batches.values(), *experiments.experiments.values())
                   if one.status == "running"]
        if running:
            out["running"] = running
        return out

    def suspected_bug_rows(category: str | None, limit: int) -> dict[str, Any]:
        """The suspected bugs, all or of one category, and how many more there are than the limit."""
        rows = [shown(bug) for bug in project.suspected_bugs.all()
                if category is None or (bug["category"] or "to_judge") == category]
        out: dict[str, Any] = {"suspected_bugs": rows[:limit]}
        if len(rows) > limit:
            out["more"] = len(rows) - limit
        return out

    sections = {"input_mappers": input_mapper_rows, "experiments": experiment_rows, "budget": project.budget.status}

    @t.tool(
        "Where the project stands; call it when resuming. Without `section`: the latest version of each "
        "input mapper, the output mapper, inputs, scenario count, experiments from all sessions, budget used, "
        "the number of "
        "`suspected_bugs` per category (`to_judge`: without one), and the `bugs`. "
        "`section` gives one part in full: `input_mappers` (every version: file, config, inputs, own and usable "
        "traces, the version it inherits from, which is current), `experiments` (id, status, input mapper, "
        "output mapper, "
        "alphabet, states), `budget` (usage, limits, remaining), `suspected_bugs` (what "
        "found it, category and reason, the queries that show it and their outputs; at most `limit`, and only "
        "those of `category` if given: 'to_judge' for those without one)."
    )
    def project_summary(
        section: Literal["input_mappers", "experiments", "budget", "suspected_bugs"] | None = None,
        category: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Gather the project state, or one section of it.

        :param section: Part to return in full, or None for the overview.
        :param category: List only the suspected bugs of this category; ``to_judge`` for those without one.
        :param limit: Most suspected bugs to list.
        :return: The overview, or ``{section: ...}``.
        """
        if section == "suspected_bugs":
            return suspected_bug_rows(category, limit)
        return overview() if section is None else {section: sections[section]()}
