"""Parallel adapter workers, and the evidence that they are independent.

Equivalence tests can run on several copies of the adapter at once (``start_learning(workers=N)``), but only if
the copies cannot see each other. Two Git adapters sharing a directory, two web clients sharing a server-side cart,
or a ``reset()`` that wipes a shared database would let one worker's queries change another's answers. Learning
would then see nondeterminism the system does not have, or learn a wrong model.

Two checks guard this:

1. Before a job uses N workers, ``check`` runs a set of words one at a time (the reference), then on all workers
   at once in lockstep: the workers reset together and take each step together. In each round every worker runs a
   different word; in the last round they all run the same word. Every concurrent run must match the reference.
   The result is kept per adapter version. If the check fails, the job runs on one worker.
2. During the job, ``confirm`` re-runs a conflict that involves a parallel run twice, on one worker. If the two
   re-runs agree with each other and not with the parallel run, the workers interfered: every parallel run of the
   job is marked interfered (kept, but no longer used as evidence) and the job stops with an ``interference``
   report.
"""

from __future__ import annotations

import random
import threading
import time
from typing import Any

from otchri.adapter.host import AdapterError, AdapterHost, AdapterTimeout
from otchri.core.inputs import InputAbstraction
from otchri.core.obstree import Conflict
from otchri.core.project import Project, Run, View
from otchri.core.store import INTERFERED

MAX_WORKERS = 32
MIN_WORDS = 8  # reference words in the independence check (at least 2 per worker)


class _Failed(Exception):
    """Another worker failed; this one stopped at the next barrier."""


def _sequential(project: Project, ab: InputAbstraction, rng: random.Random, word: tuple) -> tuple[int, list[str]]:
    run = Run(project, "independence")
    try:
        run.reset()
        for a in word:
            run.step(*ab.parse(a, rng))
    except (AdapterError, AdapterTimeout) as exc:
        run.finish(exc)
        raise
    return run.finish(), project.map_raws(run.raws)


def _lockstep(project: Project, ab: InputAbstraction, rng: random.Random, hosts: list[AdapterHost],
              words: list[tuple]) -> tuple[list[tuple[int, list[str]] | None], list[str]]:
    """Run ``words[i]`` on ``hosts[i]``, all at once: every worker resets, then takes step k, together."""
    steps = [[ab.parse(a, rng) for a in w] for w in words]
    longest = max(len(s) for s in steps)
    # the adapter host times out a hung call itself; the barrier's timeout only guards against a bug here
    barrier = threading.Barrier(len(hosts), timeout=2 * max(h.reset_timeout + h.step_timeout for h in hosts))
    results: list[tuple[int, list[str]] | None] = [None] * len(hosts)
    errors: list[str] = []

    def go(i: int) -> None:
        run = None
        try:
            run = Run(project, "independence", hosts[i])
            barrier.wait()
            run.reset()
            for k in range(longest):
                barrier.wait()
                if k < len(steps[i]):
                    run.step(*steps[i][k])
            barrier.wait()  # every worker done before any maps or records
            run_id, raws, run = run.finish(), run.raws, None  # recorded: not again if mapping fails
            results[i] = (run_id, project.map_raws(raws))
        except threading.BrokenBarrierError:
            if run is not None:
                run.finish(_Failed("another worker failed"))
        except BaseException as exc:  # noqa: BLE001 - any failure must release the other workers
            barrier.abort()
            if run is not None:
                run.finish(exc)
            errors.append(f"worker {i}: {type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=go, args=(i,), daemon=True) for i in range(len(hosts))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results, errors


def _words(view: View, alphabet: list[str], n: int, walk_len: int, rng: random.Random) -> list[tuple]:
    """Words for the check: stored words over the alphabet (they reach real states), then random ones."""
    want = max(MIN_WORDS, 2 * n)
    allowed = set(alphabet)
    stored = list(dict.fromkeys(r.inputs[:2 * walk_len] for r in reversed(view.runs)
                                if len(r.inputs) >= 2 and set(r.inputs) <= allowed))
    words = stored[:want // 2]
    while len(words) < want:
        words.append(tuple(rng.choice(alphabet) for _ in range(rng.randint(2, max(2, walk_len)))))
    return words


def check(project: Project, view: View, hosts: list[AdapterHost], alphabet: list[str], walk_len: int,
          seed: int) -> dict[str, Any]:
    """Whether ``hosts`` (the same adapter, one worker each) answer the same when run at once as one at a time."""
    n, rng, ab = len(hosts), random.Random(seed), view.abstraction
    started = time.perf_counter()
    words = _words(view, alphabet, n, walk_len, rng)
    reference = {w: _sequential(project, ab, rng, w)[1] for w in words}
    rounds = [[words[(r * n + i) % len(words)] for i in range(n)] for r in range(-(-len(words) // n))]
    rounds.append([max(words, key=len)] * n)  # all workers on the same word: collisions on names, files, accounts
    runs: list[int] = []
    differences: list[dict[str, Any]] = []
    errors: list[str] = []
    for batch in rounds:
        results, errs = _lockstep(project, ab, rng, hosts, batch)
        errors += errs
        for i, (word, res) in enumerate(zip(batch, results, strict=True)):
            if res is None:
                continue
            runs.append(res[0])
            if res[1] != reference[word]:
                j = next(k for k, (a, b) in enumerate(zip(res[1], reference[word], strict=True)) if a != b)
                differences.append({"inputs": list(word[:j + 1]), "worker": i, "alone": reference[word][j],
                                    "together": res[1][j], "run_id": res[0],
                                    "next_to": [list(w) for k, w in enumerate(batch) if k != i][:3]})
        if errors:
            break
    out: dict[str, Any] = {"ok": not differences and not errors, "workers": n, "words": len(words),
                           "concurrent_runs": len(runs), "wall_s": round(time.perf_counter() - started, 2)}
    if out["ok"]:
        return out
    project.discard_runs(runs, INTERFERED)
    for d in differences[:3]:  # same answer again on one worker: the difference came from running together
        d["alone_again"] = _sequential(project, ab, rng, tuple(d["inputs"]))[1][-1]
    out.update(differences=differences[:3], different_runs=len(differences), errors=errors[:3])
    out["explanation"] = (
        "Run at the same time, the workers did not answer as they do one at a time, so they share something: a "
        "directory, an account, a session, server-side data, or a reset() that clears what another worker uses."
        if differences else "A worker failed while running next to the others (e.g. a port, file or account "
        "already in use).")
    out["next"] = ("Give each worker its own resources, chosen by self.worker (0..N-1) in the adapter: its own "
                   "temporary directory, user account, server instance or port. Then load_adapter and start_learning "
                   "with workers again. The concurrent runs are marked interfered and do not count.")
    if differences and not all(d["alone_again"] == d["alone"] for d in differences[:3]):
        out["note"] = ("Some words gave a different answer again on one worker: the system may be "
                       "nondeterministic on its own (see the conflict reports when learning).")
    return out


def confirm(project: Project, view: View, conflict: Conflict, parallel_runs: list[int],
            seed: int) -> dict[str, Any] | None:
    """An ``interference`` report if a conflict came from running workers together, else None."""
    parallel = set(parallel_runs)
    if conflict.known_run not in parallel and conflict.observed_run not in parallel:
        return None
    rng, word = random.Random(seed), tuple(conflict.inputs)
    again = [_sequential(project, view.abstraction, rng, word) for _ in range(2)]
    alone = again[0][1][-1]
    if again[1][1][-1] != alone:
        return None  # nondeterministic on one worker too: a plain conflict
    if alone == conflict.known:
        bad, wrong = conflict.observed_run, conflict.observed
    elif alone == conflict.observed:
        bad, wrong = conflict.known_run, conflict.known
    else:
        return None
    if bad not in parallel:
        return None
    project.discard_runs(parallel_runs, INTERFERED)
    return {
        "kind": "interference",
        "cause": "workers",
        "inputs": list(word),
        "parallel_run": {"run_id": bad, "output": wrong},
        "alone": {"run_ids": [r for r, _ in again], "output": alone},
        "parallel_runs_discarded": len(parallel_runs),
        "explanation": ("A run made next to other workers disagreed with the same word run twice on one worker, "
                        "and the two lone runs agree: the workers share something (a directory, an account, "
                        "server-side data, a reset that clears what another uses). The independence check before "
                        "the job did not catch it."),
        "next": ("Give each worker its own resources (self.worker in the adapter), or learn with workers=1. Every "
                 "run this job made in parallel is marked interfered and no longer counts; runs made on one "
                 "worker are kept, so restarting re-queries only what the parallel runs answered."),
    }
