"""Parallel adapter workers, and the evidence that they are independent.

Equivalence tests can run on several copies of the adapter at once (``start_learning(oracle={'workers': N})``),
but only if the copies cannot see each other. Two Git adapters sharing a directory, two web clients sharing a
server-side cart, or a ``reset()`` that wipes a shared database would let one worker's queries change another's
answers. Learning would then see nondeterminism the system does not have, or learn a wrong model.

Two checks guard this:

1. Before a job uses N workers, ``check`` runs a set of words one at a time (the reference), then on all workers
   at once in lockstep. The workers reset and take each step together. The final round repeats the same word on all
   workers. Every concurrent run must match the reference for the same concrete steps. Failed checks fall back to
   one worker. Each run made one at a time is handed to ``admit`` as soon as it is made, so it enters the job's
   evidence through the job's checks of new runs.
2. During the job, ``confirm`` re-runs a conflict that involves a parallel run twice, on one worker. If the two
   replays agree and reproduce the other side of the conflict, the job marks all its parallel runs interfered and
   reports the evidence.
"""

from __future__ import annotations

import random
import threading
import time
from collections.abc import Callable
from typing import Any

from otchri.adapter.host import AdapterError, AdapterHost, AdapterTimeout
from otchri.core.inputs import Combo
from otchri.core.obstree import Conflict
from otchri.core.project import Project, Run, View
from otchri.core.store import INTERFERED
from otchri.learning.heuristics.bounds import Bounds

MAX_WORKERS = 32
MIN_WORDS = 8  # reference words in the independence check (at least 2 per worker)


def _sequential(project: Project, steps: list[tuple[str, Combo]],
                check_running: Callable[[], None] | None = None, *, job_id: str | None = None) -> tuple[int, list[str]]:
    """Execute a concrete comparison word from reset on the main worker.

    :param project: Project that runs and records the experiment.
    :param steps: Ordered actions and their selected parameter classes.
    :param check_running: Optional callback that raises when execution should stop.
    :param job_id: Job that scheduled the comparison, if any.
    :return: Persisted run ID and mapped outputs.
    """
    with Run(project, "independence", job_id=job_id) as run:
        if check_running:
            check_running()
        run.reset(required_steps=len(steps))
        for action, combo in steps:
            if check_running:
                check_running()
            run.step(action, combo)
        return run.finish(), project.map_raws(run.raws)


def _lockstep(project: Project, hosts: list[AdapterHost], steps: list[list[tuple[str, Combo]]],
              check_running: Callable[[], None] | None, job_id: str | None
              ) -> tuple[list[tuple[int, list[str]] | None], list[str]]:
    """Run the sequential reference steps across workers, synchronizing each step.

    :param project: Project that runs and records the experiments.
    :param hosts: Adapter hosts participating in the comparison.
    :param steps: One concrete step sequence per host.
    :param check_running: Optional callback that raises when execution should stop.
    :param job_id: Job that scheduled the comparison, if any.
    :return: Per-worker results and recoverable worker errors.
    """
    longest = max(len(s) for s in steps)
    # the adapter host times out a hung call itself; the barrier's timeout only guards against a bug here
    barrier = threading.Barrier(len(hosts), timeout=2 * max(h.reset_timeout + h.step_timeout for h in hosts))
    results: list[tuple[int, list[str]] | None] = [None] * len(hosts)
    errors: list[str] = []
    failures: list[BaseException] = []

    def go(i: int) -> None:
        """Run one worker's word and release waiting workers on error.

        :param i: Index of the worker and its assigned word.
        :return: None.
        """
        try:
            with Run(project, "independence", hosts[i], job_id=job_id, worker=hosts[i].worker) as run:
                barrier.wait()
                if check_running:
                    check_running()
                run.reset(required_steps=bool(steps[i]))
                for k in range(longest):
                    barrier.wait()
                    if k < len(steps[i]):
                        if check_running:
                            check_running()
                        run.step(*steps[i][k])
                barrier.wait()
                outputs = project.map_raws(run.raws)
                results[i] = (run.finish(), outputs)
        except threading.BrokenBarrierError:
            errors.append(f"worker {i}: independence barrier broken")
        except BaseException as exc:  # noqa: BLE001 - any failure must release the other workers
            barrier.abort()
            if isinstance(exc, (AdapterError, AdapterTimeout)):
                errors.append(f"worker {i}: {type(exc).__name__}: {exc}")
            else:
                failures.append(exc)

    threads = [threading.Thread(target=go, args=(i,), daemon=True) for i in range(len(hosts))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if failures:
        project.discard_runs([r[0] for r in results if r is not None], INTERFERED)
        raise failures[0]
    return results, errors


def _words(view: View, alphabet: list[str], n: int, walk_len: int, rng: random.Random) -> list[tuple]:
    """Select recent observation words and random words for the isolation check.

    :param view: Observation view supplying previously executed words.
    :param alphabet: Abstract inputs available for this check.
    :param n: Number of participating workers.
    :param walk_len: Maximum length of a random test word, with a minimum of two.
    :param rng: Generator used to choose random words.
    :return: Ordered test words for the sequential reference.
    """
    want = max(MIN_WORDS, 2 * n)
    allowed = set(alphabet)
    stored = list(dict.fromkeys(r.inputs[:2 * walk_len] for r in reversed(view.runs)
                                if len(r.inputs) >= 2 and set(r.inputs) <= allowed))
    words = stored[:want // 2]
    while len(words) < want:
        words.append(tuple(rng.choice(alphabet) for _ in range(rng.randint(2, max(2, walk_len)))))
    return words


def check(project: Project, view: View, hosts: list[AdapterHost], alphabet: list[str], walk_len: int,
          seed: int, check_running: Callable[[], None] | None = None, *, job_id: str | None = None,
          bounds: Bounds | None = None,
          admit: Callable[[tuple, list[str], int], None] = lambda inputs, outputs, run_id: None) -> dict[str, Any]:
    """Compare isolated execution with concurrent execution of the same concrete steps.

    :param project: Project that runs and records the experiments.
    :param view: Observation view supplying the input abstraction and recent words.
    :param hosts: Adapter hosts checked together.
    :param alphabet: Abstract inputs available for the test.
    :param walk_len: Configured maximum length of a random test word.
    :param seed: Seed for selecting words and parameter classes.
    :param check_running: Optional callback that raises when execution should stop.
    :param job_id: Job that scheduled the comparison, if any.
    :param bounds: Limits on the inputs the job can send to the system.
    :param admit: Receives the abstract inputs, outputs and run ID of each run made one at a time, when it is made;
                  may raise (the job's checks of new runs stop on a conflict).
    :return: Independence result with any observed discrepancies or errors.
    """
    n, rng, ab = len(hosts), random.Random(seed), view.abstraction
    started = time.perf_counter()
    words = _words(view, alphabet, n, walk_len, rng)
    if bounds:
        words = [bounds.split(word)[0] for word in words]
    steps = {word: [ab.parse(a, rng) for a in word] for word in dict.fromkeys(words)}
    reference = {}
    for w, chosen in steps.items():
        run_id, reference[w] = _sequential(project, chosen, check_running, job_id=job_id)
        admit(w, reference[w], run_id)
    rounds = [[words[(r * n + i) % len(words)] for i in range(n)] for r in range(-(-len(words) // n))]
    rounds.append([max(words, key=len)] * n)  # all workers on the same word: collisions on names, files, accounts
    runs: list[int] = []
    differences: list[dict[str, Any]] = []
    errors: list[str] = []
    for batch in rounds:
        try:
            results, errs = _lockstep(project, hosts, [steps[w] for w in batch], check_running, job_id)
        except BaseException:
            project.discard_runs(runs, INTERFERED)
            raise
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
        project.accept_parallel_runs(runs)
        return out
    project.discard_runs(runs, INTERFERED)
    for d in differences[:3]:
        record = project.store.run(d["run_id"])
        chosen = [(s["input"], s.get("params", {})) for s in record["steps"][:len(d["inputs"])]]
        run_id, again = _sequential(project, chosen, check_running, job_id=job_id)
        d["alone_again"] = again[-1]
        admit(tuple(d["inputs"]), again, run_id)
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


def confirm(project: Project, conflict: Conflict, parallel_runs: list[int],
            check_running: Callable[[], None] | None = None) -> dict[str, Any] | None:
    """Replay conflicting concurrent evidence twice and discard affected runs if interference is confirmed.

    :param project: Project holding the conflicting evidence.
    :param conflict: Conflicting outputs for one abstract word.
    :param parallel_runs: IDs of runs that overlapped on different workers.
    :param check_running: Optional callback that raises if the job is cancelled or has timed out.
    :return: An interference report if the replays confirm it, or None.
    """
    parallel = set(parallel_runs)
    word = conflict.inputs
    for bad, alone in ((conflict.observed_run, conflict.known), (conflict.known_run, conflict.observed)):
        if bad not in parallel:
            continue
        record = project.store.run(bad)
        steps = [(s["input"], s.get("params", {})) for s in record["steps"][:len(word)]]
        again = [_sequential(project, steps, check_running, job_id=record.get("job_id")) for _ in range(2)]
        if again[0][1] == again[1][1] and again[0][1][-1] == alone:
            break
    else:
        return None
    wrong = conflict.observed if bad == conflict.observed_run else conflict.known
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
