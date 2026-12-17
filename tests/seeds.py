"""Run one scenario for many seeds or cases, spread over processes, and report every one that failed."""

import logging
import os
import tempfile
import traceback
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from multiprocessing import get_context
from pathlib import Path

import anyio


def attempt(scenario, seed):
    """Run a scenario in a directory of its own.

    :param scenario: Async function of a seed and an existing directory.
    :param seed: The seed, or whatever tells the scenario which case to run.
    :return: None, or the failure with the calls that led to it.
    """
    logging.disable(logging.CRITICAL)
    with tempfile.TemporaryDirectory() as folder:
        try:
            anyio.run(scenario, seed, Path(folder))
        except Exception as exc:
            where = traceback.extract_tb(exc.__traceback__)[-1]
            notes = "\n".join(getattr(exc, "__notes__", ())).replace(f"{folder}/", "")
            return f"case {seed}: {type(exc).__name__} at {where.name}:{where.lineno}: {exc}\n{notes}"
    return None


def run_seeds(scenario, seeds):
    """Run a scenario for every seed and fail with the seeds that failed.

    :param scenario: Async function of a seed and an existing directory, at the top level of its module.
    :param seeds: The seeds or cases.
    :return: None.
    """
    with ProcessPoolExecutor(min(len(seeds), os.cpu_count() or 1), mp_context=get_context("spawn")) as pool:
        failed = [failure for failure in pool.map(partial(attempt, scenario), seeds) if failure]
    assert not failed, (f"{len(failed)} of {len(seeds)} cases failed; --seed N runs a seeded one alone\n\n"
                        + "\n\n".join(failed))
