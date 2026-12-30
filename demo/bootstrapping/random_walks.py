"""Send random calls of every kind to an inner Otchri and check after each what must always hold.

    uv run python demo/bootstrapping/random_walks.py SEED SECONDS [stdio]

The features of features.py each use some of the tools. These walks mix all of them. An odd seed starts from an empty
project, an even one from a project with a learned model. `stdio` also starts, stops and kills experiments.
"""

import random
import sys
import time

import outer_output_mapper as output_mapper
from features import FEATURES
from outer_input_mapper import Outer

from otchri.input_mapper import collect_actions

NEEDS_STDIO = {"start", "start_batch", "start_verify", "stop", "finish", "kill"}
JUDGING = ("bug1", "bug2", "intended1", "join12", "join21", "join_both", "by_hand")
CHECKING = ("check", "check_never", "check_absent", "same", "same_diff", "compare", "suspicious")
# the parts of the output mapper's state that a group of inputs may change
MAY_CHANGE = {
    ("map_fine", "map_coarse", "map_bad", "map_term"): {"map", "conf"},
    ("split", "split_ok", "merge", "merge_clash", "merge_all"): {"groups", "conf"},
    ("q_take", "q_put", "q_long", "volatility", "params", "growth", "again1"): {"budget", "conf"},
    ("limit", "limit0", "lift"): {"budget"},
    (*CHECKING, "fuzz"): {"bugs", "budget", "conf"},
    JUDGING: {"bugs"},
    ("scenario", "label", "label_last", "repair", "relapse", "down", "dies", "up"): set(),
}


def broken_rules(name, raw):
    """What a step broke.

    :param name: The input.
    :param raw: The input mapper's observation.
    :return: One line per broken rule.
    """
    reply, before, after = raw["reply"], output_mapper.digest(raw["before"]), output_mapper.digest(raw["after"])
    broken = output_mapper.flags(raw)
    if output_mapper.reply(raw).startswith("CRASH") or "PROTOCOL" in reply["text"]:
        broken.append(f"crash: {reply['text'][:300]}")
    running = "running" in before["exps"]
    changed = {part for part in after if after[part] != before[part]} - {"world"}
    for names, allowed in MAY_CHANGE.items():
        if name in names and not running and changed - allowed:
            broken.append(f"changed {sorted(changed - allowed)}")
    used, now = (raw[when]["budget"]["used"] for when in ("before", "after"))
    if any(now[unit] < used[unit] for unit in used):
        broken.append("the used budget went down")
    data = reply.get("data") or {}
    if reply["ok"] and name in JUDGING:
        unjudged = sum(not bug.get("category") for bug in raw["after"]["suspected_bugs"])
        if data["to_judge"] != unjudged:
            broken.append(f"to_judge is {data['to_judge']}, but {unjudged} have no category")
    if reply["ok"] and name in CHECKING:
        listed = sum(len(group["places"]) for group in data.get("found", []))
        if data.get("to_judge", 0) != listed:
            broken.append(f"to_judge is {data.get('to_judge')}, but {listed} are listed")
    return broken


def main():
    seed, seconds, stdio = int(sys.argv[1]), float(sys.argv[2]), "stdio" in sys.argv
    rng = random.Random(seed)
    config = FEATURES["judging"]["config"] | {"max_exp": 4, "stdio": stdio}
    if seed % 2:
        config["prepare"] = []
    names = [name for name in sorted(collect_actions(Outer)) if stdio or name not in NEEDS_STDIO]
    input_mapper = Outer(config)
    input_mapper.setup()
    steps, shortest = 0, {}
    end = time.monotonic() + seconds
    try:
        while time.monotonic() < end:
            input_mapper.reset()
            first = ["load_a", "map_fine", rng.choice(["learn_box", "learn_all", "split"])] if seed % 2 else []
            word = []
            for name in first + rng.choices(names, k=14):
                word.append(name)
                raw = getattr(input_mapper, name)()
                steps += 1
                if raw.get("bounded"):
                    continue
                for rule in broken_rules(name, raw):
                    if len(word) < len(shortest.get((name, rule), [None] * 100)):
                        shortest[name, rule] = list(word)
    finally:
        input_mapper.teardown()
    print(f"seed {seed}: {steps} steps, {len(shortest)} broken rules")
    for (name, rule), word in shortest.items():
        print(f"  {name}: {rule}\n    {' '.join(word)}")


if __name__ == "__main__":
    main()
