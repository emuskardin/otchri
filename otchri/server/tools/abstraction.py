"""Tools that set what learning sees: the input mapper (inputs), the output mapper (outputs), input groups, probes
that inform
them, and scenarios."""

from __future__ import annotations

import json
from typing import Any, Literal

from otchri.learning.refinement.probes import probe_params, volatility
from otchri.server.context import DEFAULT_VALIDATE_RAW_LIMIT, RawLimit, Tools, clip, need


def with_hint(summary: dict[str, Any]) -> dict[str, Any]:
    """Say what stored conflicts and terminal violations mean for learning.

    :param summary: A view summary.
    :return: The summary, with ``next`` when the stored traces conflict or go on after a terminal output.
    """
    if summary.get("conflicts"):
        summary["next"] = ("The stored traces already conflict: learning an alphabet with these inputs stops before "
                           "its first query. start_learning reports the first conflict's cause without querying, or "
                           "refine the inputs (probe, input_partitioning) or the output mapper now.")
    elif summary.get("terminal", {}).get("violations"):
        summary["next"] = ("A stored trace goes on after an output that the output mapper declares terminal "
                           "(terminal.first_violations): learning an alphabet with these inputs stops before its "
                           "first query. Take the output out of TERMINAL, or make the output mapper tell the two cases "
                           "apart, then set_output_mapper again.")
    return summary


def validation(report: dict[str, Any], raw_limit: int | None) -> dict[str, Any]:
    """Group a validation report by what the inputs returned: each raw observation once.

    :param report: ``Project.validate_input_mapper`` result.
    :param raw_limit: Preview characters per observation, None for all, 0 for none (only which inputs answered alike).
    :return: ``all_ok``, ``observed`` (a raw and the query of each input that returned it), ``failed`` inputs, and
        ``not_run``, the inputs the budget left out.
    """
    observed: dict[str, dict[str, Any]] = {}
    failed = {}
    for name, entry in report["inputs"].items():
        if not entry["ok"]:
            failed[name] = {"error": entry["error"], "query_id": entry["query_id"]}
            continue
        group = observed.setdefault(json.dumps(entry["raw"], sort_keys=True), {"raw": entry["raw"], "queries": {}})
        group["queries"][name] = entry["query_id"]
    for group in observed.values():
        if raw_limit == 0:
            del group["raw"]
        else:
            group["raw"] = clip(group["raw"], raw_limit)
    out: dict[str, Any] = {"all_ok": report["all_ok"], "observed": list(observed.values())}
    if failed:
        out["failed"] = failed
    if "not_run" in report:
        out["not_run"] = report["not_run"]
    return out


def register(t: Tools) -> None:
    """Register the abstraction tools.

    :param t: Shared tool context.
    :return: None.
    """
    project = t.project

    @t.tool(
        "Set the input mapper: the Python file that turns each abstract input into real actions (see "
        "guide('input_mapper')). Loads and versions it with its config, and returns its ID and the current learning "
        "inputs. With `validate` (default), runs each concrete input from reset: `observed` "
        "gives each distinct raw observation once with the inputs that returned it (input: query_id), `failed` "
        "the inputs that failed and why, `not_run` the inputs the budget left out. Loading an unchanged file "
        "keeps its ID and also re-validates. "
        "For a behavior-preserving revision, pass the previous input mapper ID as `same_as`: a matching replay "
        "sample allows trace reuse under the current output mapper, and raw-verified traces work with any "
        "output mapper. "
        "A refused `same_as` still loads the input mapper, without the earlier traces. Each version keeps its own "
        "input groups: loading it again restores them. A version loaded for the first time starts from the "
        "groups of `same_as`, or of the input mapper it replaces; a class they do not cover gets a group of its "
        "own, and the `input_partitioning` field lists groups added or dropped. `raw_limit` caps the characters "
        "shown per validation observation (null: all; 0: none).",
        target=True,
    )
    def set_input_mapper(
        path: str,
        config: dict[str, Any] | None = None,
        same_as: str | None = None,
        sample: int = 20,
        validate: bool = True,
        raw_limit: RawLimit = DEFAULT_VALIDATE_RAW_LIMIT,
    ) -> dict[str, Any]:
        """Install a versioned input mapper, optionally verify trace inheritance, and validate its inputs.

        :param path: Input mapper source file.
        :param config: Configuration supplied to the input mapper.
        :param same_as: Earlier version whose evidence to verify.
        :param sample: Maximum traces to replay.
        :param validate: Run every input once from the initial state.
        :param raw_limit: Preview characters per validation observation, None for the full value, 0 for none.
        :return: Input mapper identity, inputs, any inheritance result, and the validation report.
        """
        before = project.store.input_mapper(project.input_mapper_id) if project.input_mapper_id else None
        res = project.set_input_mapper(path, config, same_as=same_as, sample=sample)
        inputs = res["inputs"]
        # the agent has seen these descriptions: this session's set_input_mapper returned them for the previous version
        if before is not None and t.shown_inputs.get(before["id"]) == inputs:
            res["inputs"] = sorted(inputs)
            res["inputs_unchanged"] = True
            if before["params"] == res.get("params"):
                res.pop("params", None)
        if validate:
            res["validation"] = validation(project.validate_input_mapper(), raw_limit)
        t.shown_inputs[res["input_mapper_id"]] = inputs
        return res

    @t.tool(
        "Set the output mapper: the Python file whose abstract(raw) -> str turns each raw output into a symbol "
        "(see guide('output_mapper')). Every stored trace is re-abstracted immediately, without querying the system: "
        "returns distinct outputs (each with the number of steps, not traces, that gave it), symbols per input, "
        "conflicts and terminal violations under the new output mapper.",
        target=True,
    )
    def set_output_mapper(path: str) -> dict[str, Any]:
        """Install an output mapper and reinterpret eligible stored traces.

        :param path: Python output mapper file.
        :return: The new observation summary or output mapper error.
        """
        return with_hint(project.set_output_mapper(path))

    @t.tool("List the current inputs and parameter groups with no arguments, or change the groups. "
            "`split=input` splits an action into named groups. `groups` is an object keyed by group name "
            "with a filter `{param: [classes]}` or a list of combinations `[{param: class}, ...]` as each value. "
            "Pass `probe(kind='params')`'s `suggested_groups`, or omit `groups` for one group per class combination. "
            "`merge=[inputs]` joins groups of one action into one "
            "group; `name` names it (merge=['edit[a]', 'edit[b]'], name='ok' gives edit[ok]), e.g. on "
            "experiment_status's merge_candidates; merging all of them, or naming the action, "
            "makes it one coarse input again. The groups belong to the current input mapper version. Stored traces and "
            "scenarios are re-abstracted, without queries.")
    def input_partitioning(split: str | None = None, groups: dict[str, Any] | None = None,
                           merge: list[str] | None = None, name: str | None = None) -> dict[str, Any]:
        """List the current input groups, split an input, or merge groups of one action.

        :param split: Input to split.
        :param groups: Object keyed by group name, or None to split by class combination.
        :param merge: Inputs of one action to combine.
        :param name: Optional name for the merged group.
        :return: Current inputs and groups, or updated inputs and an observation summary.
        """
        if split is None and groups is None and merge is None and name is None:
            if project.input_mapper_id is None:
                return {"inputs": {}, "groups": {}}
            ab = project.input_abstraction()
            return {"inputs": ab.symbols(), "groups": ab.partition}
        if (split is None) == (merge is None):
            raise ValueError("give exactly one of split or merge")
        with project.target.access():
            ab = project.input_abstraction()
            if split is not None:
                out = project.set_partition(ab.split(split, groups), reason=f"split {split}")
            else:
                out = project.set_partition(ab.merge(merge, name), reason=f"merge {merge}")
            if "view" in out:
                out["view"] = with_hint(out["view"])
        return out

    @t.tool(
        "Probe the system to choose the abstraction. `volatility`: run the word `inputs` `repeats` times and "
        "report, per step, which raw fields change between identical queries (ids, tokens, timestamps, reworded "
        "messages): those must not reach the output symbols; with an output mapper set, also says whether its symbols "
        "are stable. `params`: run `input` under each of its parameter classes, after each of `prefixes` and "
        "followed by each of `suffixes`, and group the classes that behave alike: a proposal for "
        "input_partitioning(split=...). The reported outputs start at the probed input, after the prefix. "
        "Inputs are abstract or concrete; an input that stands for several classes "
        "sends one of them at random, drawn once for all repeats or all classes compared and named in `sent` "
        "(volatility) or `prefix_sent`/`suffix_sent` (params), so spell a concrete one such as "
        "`edit(text=short)` to choose.",
        target=True,
    )
    def probe(
        kind: Literal["volatility", "params"],
        inputs: list[str] | None = None,
        repeats: int = 3,
        input: str | None = None,
        prefixes: list[list[str]] | None = None,  # noqa: A002
        suffixes: list[list[str]] | None = None,
    ) -> dict[str, Any]:
        """Run the probe of one kind.

        :param kind: volatility or params.
        :param inputs: Word to repeat (volatility).
        :param repeats: Number of repetitions (volatility).
        :param input: Input whose classes to compare (params).
        :param prefixes: Words before the input (params).
        :param suffixes: Words after the input (params).
        :return: Variable fields and output mapper stability, or suggested groups, with evidence query IDs.
        """
        if kind == "volatility":
            need(kind, inputs=inputs)
            return volatility(project, inputs, repeats)
        need(kind, input=input)
        return probe_params(project, input, prefixes, suffixes)

    @t.tool("Add risky input sequences for learning as `[{inputs, rationale}, ...]`. With `start_learning`'s oracle "
            "kind `combined` (what `auto` picks when there are scenarios) or `scenarios`, the finished model is tested "
            "with each of them. No other test starts from them: to see what comes after one, propose a longer one.")
    def propose_scenarios(scenarios: list[dict[str, Any]]) -> dict[str, Any]:
        """Store words for the scenario oracle.

        :param scenarios: Input words with optional explanations.
        :return: Number and current projection of all scenarios.
        """
        current = project.add_scenarios(scenarios)
        return {"scenarios": len(current), "all": current}
