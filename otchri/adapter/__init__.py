"""The adapter contract: the code an agent writes so Otchri can drive a target system.

An adapter is one Python file with one ``Adapter`` subclass. Each method decorated with ``@action`` is an
*abstract input*: calling it concretizes the input (builds and sends a real request) and returns the raw
observation, any JSON-serializable value. ``reset`` brings the target back to its initial state; Otchri calls it
before every query. The adapter may keep per-run concrete state (a session token, the last order id) on ``self``;
it must clear that state in ``reset``.

The adapter never abstracts outputs: it returns what it saw. Abstraction is the mapper's job, so raw observations
can be re-abstracted later without querying the system again.

Parameters: an action can declare named *classes* of concrete values, ``@action(params={"qty": {"one": 1,
"zero": 0, "negative": -1}})``; the method then receives ``qty``. A class value may be a zero-argument callable
that produces a fresh value. Otchri chooses the class for every step and records it. All classes of an action
start as one abstract input; when they behave differently, the input is split (``split_input``) and the stored
traces are re-abstracted, as with a mapper change.

Parallel workers: ``start_learning(workers=N)`` runs N copies of the adapter, each in its own process, and sends
equivalence tests to them concurrently. ``self.worker`` (0..N-1) tells a copy which one it is: give each its own
resources (temporary directory, account, server instance, port) so the copies cannot see each other. Otchri
checks this before using them and stops if they interfere.

Example::

    import httpx
    from otchri.adapter import Adapter, action

    class Shop(Adapter):
        def setup(self):
            self.http = httpx.Client(base_url=self.config["base_url"])

        def reset(self):
            self.http.post("/__reset")
            self.token = None

        @action(doc="log in with valid credentials")
        def login(self):
            r = self.http.post("/login", json={"username": "alice", "password": "pw"})
            self.token = r.json().get("token")
            return {"status": r.status_code, "body": r.json()}
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

ACTION_ATTR = "__otchri_action__"


class Adapter:
    """Base class for agent-written adapters. Runs in a separate worker process."""

    def __init__(self, config: dict[str, Any], worker: int = 0):
        self.config = config
        self.worker = worker  # which parallel copy this is; 0 when learning runs on one worker

    def setup(self) -> None:
        """Called once after the adapter is loaded (open clients, connections)."""

    def reset(self) -> None:
        """Bring the target to its initial state and clear per-run adapter state."""
        raise NotImplementedError

    def teardown(self) -> None:
        """Called once before the worker exits."""


def action(name: str | None = None, *, doc: str = "",
           params: dict[str, dict[str, Any]] | None = None) -> Callable[[Callable], Callable]:
    """Mark a method as an abstract input. ``name`` defaults to the method name.

    ``params`` maps each parameter of the method to its value classes, ``{class name: value or callable}``.
    """
    params = params or {}
    for p, classes in params.items():
        if not isinstance(classes, dict) or not classes:
            raise ValueError(f"parameter {p!r} needs a non-empty dict of value classes")
        bad = [c for c in classes if not isinstance(c, str) or not c.isidentifier()]
        if bad:
            raise ValueError(f"class names of {p!r} must be identifiers, got {bad}")

    def deco(fn: Callable) -> Callable:
        setattr(fn, ACTION_ATTR, {"name": name or fn.__name__, "doc": doc or (fn.__doc__ or "").strip(),
                                  "params": params})
        return fn

    return deco


def collect_actions(cls: type) -> dict[str, dict[str, Any]]:
    """``{input name: {"method": attribute name, "doc": ..., "params": {param: {class: value}}}}``."""
    found: dict[str, dict[str, Any]] = {}
    for attr in dir(cls):
        meta = getattr(getattr(cls, attr, None), ACTION_ATTR, None)
        if meta is None:
            continue
        if meta["name"] in found:
            raise ValueError(f"duplicate action name {meta['name']!r}")
        found[meta["name"]] = {"method": attr, "doc": meta["doc"], "params": meta["params"]}
    return found


def concrete_values(params: dict[str, dict[str, Any]], chosen: dict[str, str]) -> dict[str, Any]:
    """Keyword arguments for one step: the value of the chosen class of every parameter. Otchri always chooses a
    class for every parameter (and records it), so a missing or unknown one is an error."""
    if set(chosen) != set(params):
        raise KeyError(f"expected a class for each of {sorted(params)}, got {sorted(chosen)}")
    out = {}
    for p, c in chosen.items():
        if c not in params[p]:
            raise KeyError(f"unknown class {c!r} of parameter {p!r}; classes: {list(params[p])}")
        v = params[p][c]
        out[p] = v() if callable(v) else v
    return out
