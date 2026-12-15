"""Tools on the evidence and the project: run a word, read stored runs and observations, the project summary,
the budget, and findings."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from otchri.adapter.host import AdapterError, AdapterTimeout
from otchri.analysis import replay
from otchri.core.candidates import DISMISSED, RECORDED, REPRODUCED, shown
from otchri.server.context import DEFAULT_RAW_LIMIT, RawLimit, Tools, clip, label


def register(t: Tools) -> None:
    """Register the evidence and project tools.

    :param t: Shared tool context.
    :return: None.
    """
    project, jobs = t.project, t.jobs

    @t.tool("Run abstract or concrete inputs from reset and store the trace. Returns mapped outputs, or raw "
            "observations with `raw=true` or before a mapper is loaded. `raw_limit=null` shows full observations. "
            "`candidate` instead replays a finding candidate (from check_model, fuzz_values, a property or a "
            "nondeterminism report): every run it expects, on the adapter version it names, with the same concrete "
            "inputs each time, and sets it reproduced or not_reproduced; `raw=true` adds each run's raw "
            "observations.", target=True)
    def run_word(inputs: list[str] | None = None, raw: bool = False, raw_limit: RawLimit = DEFAULT_RAW_LIMIT,
                 candidate: str | None = None) -> dict[str, Any]:
        """Execute a word and store its concrete trace, or replay a candidate.

        :param inputs: Abstract or concrete input spellings.
        :param raw: Return raw observations instead of symbols.
        :param raw_limit: Preview characters per raw observation, or None for the full value.
        :param candidate: Candidate to replay instead of a word.
        :return: The run ID, outcome, and observations; for a candidate, its status and each run.
        """
        if (inputs is None) == (candidate is None):
            raise ValueError("give exactly one of inputs or candidate")
        if candidate is not None:
            res = replay.replay(project, candidate, raw=raw)
            for run in res["runs"] if raw else ():
                run["raw"] = [clip(r, raw_limit) for r in run["raw"]]
            return res
        res = project.run_word(inputs)
        if project.mapper_id and not raw:
            try:
                outputs = project.map_raws([step["raw"] for step in res["steps"]])
            except (AdapterError, AdapterTimeout):  # the mapper fails on this observation: show it raw
                outputs = None
            if outputs is not None and len(outputs) == len(res["steps"]):
                for step, out in zip(res["steps"], outputs, strict=True):
                    del step["raw"]
                    step["output"] = out
                return res
        for step in res["steps"]:
            step["raw"] = clip(step["raw"], raw_limit)
        return res

    @t.tool("Stored runs. With `run_id`: that run with its raw observations (`raw_limit` caps the characters per "
            "observation, null: all). Without: the most recent runs, newest first, by default only the current "
            "adapter's.")
    def runs(run_id: int | None = None, limit: int = 20, current_adapter_only: bool = True,
             raw_limit: RawLimit = DEFAULT_RAW_LIMIT) -> dict[str, Any]:
        """Read one stored run, or list recent ones.

        :param run_id: Run to read, or None to list.
        :param limit: Maximum runs to list.
        :param current_adapter_only: List only the current adapter's runs.
        :param raw_limit: Preview characters per raw observation, or None for the full value.
        :return: The run with its observations, or ``{"runs": [...]}``.
        """
        if run_id is None:
            return {"runs": project.store.list_runs(project.adapter_id if current_adapter_only else None, limit)}
        run = project.store.run(run_id)
        if run is None:
            raise ValueError(f"no run {run_id}")
        for step in run["steps"]:
            step["raw"] = clip(step["raw"], raw_limit)
        return run

    @t.tool("Stored traces as seen through the current mapper: distinct outputs, symbols per input, conflicts.")
    def observations() -> dict[str, Any]:
        """Summarize evidence under the current abstraction.

        :return: Output, conflict, and terminal-violation counts and examples.
        """
        return project.view().summary(terminal=project.terminal_outputs())

    @t.tool("Set budget limits (max_queries, max_steps, max_wall_s); null removes a limit. Returns usage, limits "
            "and what remains.")
    def set_budget(max_queries: int | None = None, max_steps: int | None = None,
                   max_wall_s: float | None = None) -> dict[str, Any]:
        """Update the project's execution limits.

        :param max_queries: Maximum reset queries, or None to remove the limit.
        :param max_steps: Maximum dispatched steps, or None to remove the limit.
        :param max_wall_s: Maximum cumulative run time, or None to remove the limit.
        :return: Current usage, limits, and remaining budget.
        """
        return project.set_budget(max_queries=max_queries, max_steps=max_steps, max_wall_s=max_wall_s)

    @t.tool("Save a confirmed `finding` with replay evidence, a `note`, an open `question`, or a `retracted` "
            "entry. Pass `id` to update an existing entry. `candidate_id` fills in the word, jobs and runs of a "
            "candidate (and its title, unless given); a `finding` needs a reproduced candidate. With `id` too, the "
            "candidate joins that finding, adding its jobs and runs (e.g. one bug seen at two abstraction levels). "
            "`kind='retracted'` with `candidate_id` (one ID or a list) dismisses the candidates, with `detail` as "
            "the reason, and retracts the findings already recorded from them; it adds no entry of its own.")
    def record_finding(title: str | None = None, detail: str = "", kind: str = "finding",
                       inputs: list[str] | None = None, job_ids: list[str] | None = None,
                       run_ids: list[int] | None = None, id: str | None = None,  # noqa: A002
                       candidate_id: str | list[str] | None = None) -> dict[str, Any]:
        """Create or update a finding in the project, or dismiss candidates.

        :param title: Short finding name.
        :param detail: Explanation and evidence.
        :param kind: Finding, note, question, or retracted.
        :param inputs: Relevant input word.
        :param job_ids: Supporting learning jobs.
        :param run_ids: Supporting concrete runs.
        :param id: Existing finding to update.
        :param candidate_id: Candidate the entry is about; for ``retracted``, one or more to dismiss.
        :return: The saved finding, or the dismissed candidates and retracted findings.
        """
        if kind == "retracted" and candidate_id is not None and id is None:
            return dismiss([candidate_id] if isinstance(candidate_id, str) else candidate_id, detail)
        if isinstance(candidate_id, list):
            raise ValueError("a list of candidate_id is only for kind='retracted'")
        c = None
        if candidate_id is not None:
            c = project.candidates.get(candidate_id)
            if kind == "finding" and c["status"] not in (REPRODUCED, RECORDED):
                raise ValueError(f"candidate {candidate_id} is {c['status']}: replay it with "
                                 f"run_word(candidate='{candidate_id}') first, or record it as a question")
            old = next((f for f in project.findings() if f["id"] == id), {}) if id is not None else {}
            title = title or old.get("title") or c["title"]
            detail = detail or old.get("detail", "")
            inputs = inputs or old.get("inputs") or c["expect"][0]["word"]
            # a candidate added to an existing finding adds its jobs and runs to the finding's
            job_ids = job_ids or list(dict.fromkeys([*old.get("jobs", []), *c["job_ids"]]))
            run_ids = run_ids or list(dict.fromkeys([*old.get("runs", []), *c["run_ids"]]))
        if not title:
            raise ValueError("record_finding needs a title or a candidate_id")
        entry = project.record_finding(title, detail, kind, finding_id=id, inputs=inputs, jobs=job_ids,
                                       runs=run_ids)
        if c is not None:
            project.candidates.update(c["id"], status=DISMISSED if kind == "retracted" else RECORDED,
                                      finding=entry["id"])
            entry = entry | {"candidate": c["id"]}
        return entry

    def dismiss(ids: list[str], reason: str) -> dict[str, Any]:
        """Dismiss candidates, and retract the findings recorded from them.

        :param ids: Candidate IDs.
        :param reason: Why the behaviour is allowed or not a bug.
        :return: The dismissed candidate IDs and the retracted finding IDs.
        """
        found = [project.candidates.get(cid) for cid in ids]  # every ID is checked before anything changes
        retracted = []
        for c in found:
            if c.get("finding"):
                old = next((f for f in project.findings() if f["id"] == c["finding"]), None)
                if old is not None and old["kind"] != "retracted":
                    project.record_finding(old["title"], reason or old.get("detail", ""), "retracted",
                                           finding_id=old["id"], inputs=old.get("inputs"), jobs=old.get("jobs"),
                                           runs=old.get("runs"))
                    retracted.append(old["id"])
            project.candidates.update(c["id"], status=DISMISSED, **({"reason": reason} if reason else {}))
        out: dict[str, Any] = {"dismissed": [c["id"] for c in found]}
        if retracted:
            out["retracted_findings"] = retracted
        return out

    def adapter_rows() -> list[dict[str, Any]]:
        """Every adapter version with its usable traces."""
        return project.adapters()

    def job_rows() -> list[dict[str, Any]]:
        """Every learning job, earlier sessions' included."""
        out = []
        for j in jobs.jobs.values():
            m = j.latest_model
            row = {"job_id": j.id, "status": j.status, "adapter_id": j.params["adapter_id"],
                   "mapper_id": j.params["mapper_id"], "alphabet": j.params["alphabet"],
                   "states": len(m["states"]) if m else None}
            if j.earlier:
                row["session"] = "earlier"
            out.append(row)
        return out

    def overview() -> dict[str, Any]:
        """The short project summary: latest version per adapter, mapper, inputs, jobs, findings, budget used."""
        labels: dict[str, str] = {}
        latest: dict[str, dict[str, Any]] = {}
        versions = project.adapters()
        origins: dict[str, set[str]] = {}
        for a in versions:
            origins.setdefault(Path(a["origin"]).name if a["origin"] else "?", set()).add(a["origin"])
        for a in versions:
            shared = len(origins[Path(a["origin"]).name if a["origin"] else "?"]) > 1
            name = labels[a["id"]] = label(a["origin"], a["config"], full=shared)
            entry = latest.setdefault(name, {"versions": 0})
            entry |= {"id": a["id"], "traces": a["traces"], "versions": entry["versions"] + 1}
            entry.pop("current", None)  # the flag belongs to the version shown, the latest one
            if a["current"]:
                entry["current"] = True
        mid = project.mapper_id
        findings = project.findings()
        job_lines = []
        for j in jobs.jobs.values():
            m = j.latest_model
            size = f"{len(m['states'])} states" if m else "no model"
            line = (f"{j.id} {j.status}, {size} | {labels.get(j.params['adapter_id'], j.params['adapter_id'])} | "
                    f"{','.join(j.params['alphabet'])}")
            job_lines.append(line + (" | earlier session" if j.earlier else ""))
        out: dict[str, Any] = {
            "adapters": latest, "current_adapter": project.adapter_id,
            "mapper": {"id": mid, "path": project.store.mapper_origin(mid)} if mid else None,
            "inputs": sorted(project.inputs()) if project.adapter_id else [],
            "scenarios": len(project.store.get_meta("scenarios", [])),
            "jobs": job_lines, "findings": [f for f in findings if f["kind"] != "retracted"],
            "budget_used": project.store.counts()}
        retracted = len(findings) - len(out["findings"])
        if retracted:
            out["retracted_findings"] = retracted
        candidates = project.candidates.counts()
        if candidates:
            out["candidates"] = candidates
        running = [b.id for b in jobs.batches.values() if b.status == "running"]
        running += [j.id for j in jobs.jobs.values() if j.status == "running"]
        if running:
            out["running"] = running
        return out

    sections = {"adapters": adapter_rows, "jobs": job_rows, "budget": project.budget_status,
                "findings": project.findings,
                "candidates": lambda: [shown(c) for c in project.candidates.all()]}

    @t.tool("Where the project stands; call it when resuming. Without `section`: the latest version of each "
            "adapter, the mapper, inputs, scenario count, jobs from all sessions, findings (retracted ones only "
            "counted), candidates per status, and budget used. "
            "`section` gives one part in full: `adapters` (every version: file, config, inputs, own and usable "
            "traces, the version it inherits from, which is current), `jobs` (id, status, adapter, mapper, "
            "alphabet, states), `budget` (usage, limits, remaining), `findings`, `candidates` (finding "
            "candidates: source, title, status, the runs that show them).")
    def project_summary(section: Literal["adapters", "jobs", "budget", "findings", "candidates"] | None = None
                        ) -> dict[str, Any]:
        """Gather the project state, or one section of it.

        :param section: Part to return in full, or None for the overview.
        :return: The overview, or ``{section: ...}``.
        """
        return overview() if section is None else {section: sections[section]()}
