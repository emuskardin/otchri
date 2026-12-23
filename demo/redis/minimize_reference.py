"""The smallest Mealy machine of ref_watch_types_adapter.py over an alphabet, found without Otchri, and the states of
histories in it. It explores the reference by replaying histories; a reference state is named by its key, watch, dirty
flag and by what the queue would do on each type of key (run with the reference's own `_run`), so that queues that
behave alike are one state. Then it merges states that cannot be told apart (partition refinement).

usage: python3 -I minimize_reference.py INPUT,INPUT,... [--words EXPECTED.json] [--pairs PAIRS.json]
  --words: run the words of an expected-outputs file and compare
  --pairs: for each {"a","b","same"} say whether the two histories end in the same state of the smallest machine
"""
import copy
import importlib.util
import json
import os
import sys
from pathlib import Path

here = os.path.dirname(os.path.abspath(__file__))


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(here, filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ref, mapper = load("ref", "ref_watch_types_adapter.py"), load("mapper", "redis_mapper.py")
adapter = ref.RedisWatchTypesRef.__new__(ref.RedisWatchTypesRef)


def replay(history):
    adapter.reset()
    return [mapper.abstract(getattr(adapter, i)()) for i in history]


def canonical():
    """The state after the last replay, as a hashable name."""
    queue = adapter.queue
    effect = None
    if queue is not None:
        saved = copy.copy((adapter.key, adapter.watching, adapter.dirty, adapter.queue))
        effect = [len(queue) > 0]
        for key in (None, "str", "set"):
            adapter.key = key
            replies = [adapter._run(op)[0] for op in queue]
            effect.append((adapter.key, any(r["t"] == "error" for r in replies)))
        adapter.key, adapter.watching, adapter.dirty, adapter.queue = saved
    return (adapter.key, adapter.watching, adapter.dirty, queue is None, tuple(map(str, effect or ())))


alphabet = sys.argv[1].split(",")
histories = {}  # canonical name -> shortest history
replay([])
histories[canonical()] = []
frontier = [[]]
while frontier:
    nxt = []
    for h in frontier:
        for i in alphabet:
            replay(h + [i])
            c = canonical()
            if c not in histories:
                histories[c] = h + [i]
                nxt.append(h + [i])
    frontier = nxt
names = list(histories)
out, succ = {}, {}
for c in names:
    for i in alphabet:
        h = histories[c]
        o = replay(h + [i])[-1]
        out[c, i] = o
        replay(h + [i])
        succ[c, i] = canonical()
block = {c: 0 for c in names}
while True:
    sig = {c: (block[c], tuple((out[c, i], block[succ[c, i]]) for i in alphabet)) for c in names}
    ids = {}
    new = {c: ids.setdefault(sig[c], len(ids)) for c in names}
    if len(set(new.values())) == len(set(block.values())):
        block = new
        break
    block = new
print(f"reference states explored: {len(names)}; smallest machine: {len(set(block.values()))} states")


def state_of(history):
    replay(history)
    return block[canonical()]


if "--words" in sys.argv:
    expected = json.loads(Path(sys.argv[sys.argv.index("--words") + 1]).read_text())
    bad = [e for e in expected if replay(e["inputs"]) != e["outputs"]]
    for e in bad:
        print("DIFF words", e["inputs"], "\n  predicted:", e["outputs"], "\n  reference:", replay(e["inputs"]))
    print(f"words: the reference agrees with {len(expected) - len(bad)} of {len(expected)} predictions")
if "--pairs" in sys.argv:
    pairs = json.loads(Path(sys.argv[sys.argv.index("--pairs") + 1]).read_text())
    bad = [p for p in pairs if (state_of(p["a"]) == state_of(p["b"])) != p["same"]]
    for p in bad:
        print("DIFF pair", p["a"], "vs", p["b"], "predicted same =", p["same"], "-", p["why"])
    print(f"pairs: the smallest machine agrees with {len(pairs) - len(bad)} of {len(pairs)} predictions")
