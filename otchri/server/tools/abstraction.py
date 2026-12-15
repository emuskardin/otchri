"""Tools that set what learning sees: the adapter (inputs), the mapper (outputs), input groups, probes that inform
them, and scenarios."""

from __future__ import annotations

from typing import Any, Literal

from otchri.learning.heuristics.refinement import probe_params, volatility
from otchri.server.context import DEFAULT_VALIDATE_RAW_LIMIT, RawLimit, Tools, clip, need


def with_hint(summary: dict[str, Any]) -> dict[str, Any]:
    """Say what stored conflicts mean for learning.

    :param summary: A view summary.
    :return: The summary, with ``next`` when the stored traces conflict.
    """
    if summary.get("conflicts"):
        summary["next"] = ("The stored traces already conflict: learning an alphabet with these inputs stops before "
                           "its first query. start_learning reports the first conflict's cause without querying, or "
                           "refine the inputs (probe, input_groups) or the mapper now.")
    return summary


def register(t: Tools) -> None:
    """Register the abstraction tools.

    :param t: Shared tool context.
    :return: None.
    """
    project = t.project

    @t.tool("Load and version a Python adapter with its config (see guide('adapter')). Returns its ID and inputs, "
            "and with `validate` (default) runs every input once from the initial state and reports what each "
            "returns or why it failed; loading an unchanged file again keeps its ID, so that also re-validates. "
            "For a behavior-preserving revision, pass the previous adapter ID as `same_as`: a matching replay "
            "sample allows trace reuse under the current mapper, and raw-verified traces work with any mapper. "
            "Input groups carry over: a class the groups do not cover gets a group of its own (`input_groups` "
            "says so). `raw_limit` caps the characters shown per validation observation (null: all).", target=True)
    def load_adapter(path: str, config: dict[str, Any] | None = None, same_as: str | None = None,
                     sample: int = 20, validate: bool = True,
                     raw_limit: RawLimit = DEFAULT_VALIDATE_RAW_LIMIT) -> dict[str, Any]:
        """Install a versioned adapter, optionally verify trace inheritance, and validate its inputs.

        :param path: Adapter source file.
        :param config: Configuration supplied to the adapter.
        :param same_as: Earlier version whose evidence to verify.
        :param sample: Maximum traces to replay.
        :param validate: Run every input once from the initial state.
        :param raw_limit: Preview characters per validation observation, or None for the full value.
        :return: Adapter identity, inputs, any inheritance result, and the validation report.
        """
        before = project.store.adapter(project.adapter_id) if project.adapter_id else None
        res = project.load_adapter(path, config, same_as=same_as, sample=sample)
        # the agent has seen these descriptions: this session's load_adapter returned them for the previous version
        if before is not None and before["id"] in t.shown_inputs and before["inputs"] == res["inputs"]:
            res["inputs"] = sorted(res["inputs"])
            res["inputs_unchanged"] = True
            if before["params"] == res.get("params"):
                res.pop("params", None)
        t.shown_inputs.add(res["adapter_id"])
        if validate:
            report = project.validate_adapter()
            for entry in report["inputs"].values():
                if "raw" in entry:
                    entry["raw"] = clip(entry["raw"], raw_limit)
            res["validation"] = {"all_ok": report["all_ok"], "inputs": report["inputs"]}
        return res

    @t.tool("Install a mapper file (abstract(raw) -> str, see guide('mapper')). Every stored trace is re-abstracted "
            "immediately, without querying the system: returns distinct outputs, symbols per input and conflicts "
            "under the new mapper.", target=True)
    def set_mapper(path: str) -> dict[str, Any]:
        """Install a mapper and reinterpret eligible stored traces.

        :param path: Python mapper file.
        :return: The new observation summary or mapper error.
        """
        return with_hint(project.set_mapper(path))

    @t.tool("Group an action's parameter classes into abstract inputs. `split=input` splits it into named groups "
            "(`groups`: `{name: {param: [classes]}}` or `{name: [{param: class}, ...]}`; omit for one group per "
            "class combination), e.g. `add_item[valid]`. `merge=[inputs]` joins groups of one action into one "
            "(`name` optional), e.g. on job_status's merge_candidates; merging all of them, or naming the action, "
            "makes it one coarse input again. Stored traces and scenarios are re-abstracted, without queries.",
            target=True)
    def input_groups(split: str | None = None, groups: dict[str, Any] | list[Any] | None = None,
                     merge: list[str] | None = None, name: str | None = None) -> dict[str, Any]:
        """Split an input into class groups, or merge groups of one action.

        :param split: Input to split.
        :param groups: Named groups for the split, or None to split by class combination.
        :param merge: Inputs of one action to combine.
        :param name: Optional name for the merged group.
        :return: Updated inputs and observation summary.
        """
        if (split is None) == (merge is None):
            raise ValueError("give exactly one of split or merge")
        ab = project.input_abstraction()
        if split is not None:
            out = project.set_partition(ab.split(split, groups), reason=f"split {split}")
        else:
            out = project.set_partition(ab.merge(merge, name), reason=f"merge {merge}")
        if "view" in out:
            out["view"] = with_hint(out["view"])
        return out

    @t.tool("Probe the system to choose the abstraction. `volatility`: run the word `inputs` `repeats` times and "
            "report, per step, which raw fields change between identical runs (ids, tokens, timestamps, reworded "
            "messages): those must not reach the output symbols; with a mapper set, also says whether its symbols "
            "are stable. `params`: run `input` under each of its parameter classes, after each of `prefixes` and "
            "followed by each of `suffixes`, and group the classes that behave alike: a proposal for "
            "input_groups(split=...). Inputs are abstract or concrete; an input that stands for several classes "
            "sends one of them at random (volatility draws once for all repeats and names it in `sent`), so spell "
            "a concrete one such as `edit(text=short)` to choose.", target=True)
    def probe(kind: Literal["volatility", "params"], inputs: list[str] | None = None, repeats: int = 3,
              input: str | None = None, prefixes: list[list[str]] | None = None,  # noqa: A002
              suffixes: list[list[str]] | None = None) -> dict[str, Any]:
        """Run the probe of one kind.

        :param kind: volatility or params.
        :param inputs: Word to repeat (volatility).
        :param repeats: Number of repetitions (volatility).
        :param input: Input whose classes to compare (params).
        :param prefixes: Words before the input (params).
        :param suffixes: Words after the input (params).
        :return: Variable fields and mapper stability, or suggested groups, with evidence run IDs.
        """
        if kind == "volatility":
            need(kind, inputs=inputs)
            return volatility(project, inputs, repeats)
        need(kind, input=input)
        return probe_params(project, input, prefixes, suffixes)

    @t.tool("Add risky input sequences for learning as `[{inputs, rationale}, ...]`. Combined mode checks them and "
            "starts extra walks at their endpoints.")
    def propose_scenarios(scenarios: list[dict[str, Any]]) -> dict[str, Any]:
        """Store words for the scenario oracle.

        :param scenarios: Input words with optional explanations.
        :return: Number and current projection of all scenarios.
        """
        current = project.add_scenarios(scenarios)
        return {"scenarios": len(current), "all": current}
