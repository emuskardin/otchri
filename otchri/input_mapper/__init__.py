"""The input mapper contract: the code an agent writes so Otchri can drive a target system.

An input mapper is one Python file with one ``InputMapper`` subclass. Each method decorated with ``@action`` or
``@action(...)`` is an *abstract input*. Calling it concretizes the input (builds and sends a real request)
and returns the raw observation, any JSON-serializable value. Otchri calls ``reset`` before each query to restore
the target's initial state. The input mapper may keep per-query concrete state (a session token, the last order id)
on ``self`` and must clear it in ``reset``.

The input mapper returns what it saw. The output mapper turns each raw observation into a symbol and can be
changed later without querying the system again.

Parameters: an action can declare named *classes* of concrete values, ``@action(params={"qty": {"one": 1,
"zero": 0, "negative": -1}})``; the method then receives ``qty``. A class value may be a zero-argument callable
that produces a fresh value. Otchri chooses the class for every step and records it. All classes of an action
start as one abstract input; when they behave differently, the input is split (``input_partitioning``) and the stored
traces are re-abstracted, as with an output mapper change.

Parallel workers: ``start_learning(oracle={'workers': N})`` runs N copies of the input mapper, each in its own
process, and sends equivalence tests to them concurrently. ``self.worker`` (0..N-1) tells a copy which one it is:
give each its own resources (temporary directory, account, server instance, port) so the copies cannot see each
other. Otchri checks this before using them, and goes on with one worker if they interfere.

Example::

    import httpx
    from otchri.input_mapper import InputMapper, action

    class Shop(InputMapper):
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


class InputMapper:
    """Base class for agent-written input mappers. Runs in a separate worker process."""

    def __init__(self, config: dict[str, Any], worker: int = 0):
        """Store the worker configuration.

        :param config: Input mapper-specific configuration.
        :param worker: Zero-based worker index.
        :return: None.
        """
        self.config = config
        self.worker = worker  # which parallel copy this is; 0 when learning runs on one worker

    def setup(self) -> None:
        """Open resources during worker startup.

        :return: None.
        """

    def reset(self) -> None:
        """Restore the target and input mapper state before each query.

        :return: None.
        """
        raise NotImplementedError

    def teardown(self) -> None:
        """Release resources during a graceful worker shutdown.

        :return: None.
        """

    def reusable_prefix(self, raws: list[Any]) -> int:
        """Optional, for set_input_mapper(same_as=...): how many leading steps of an earlier version's trace this
        version would answer the same. Override it when this version changes behaviour only past some point, e.g.
        a bound added after diagnose_growth: return the number of steps up to the observation where the bound is
        reached. Otchri replays a sample of the cut traces to check, then reuses every trace up to its cut, instead
        of discarding them all at the first difference. Not overridden: a trace is reused whole or not at all.

        :param raws: Raw observations of one earlier trace, in step order.
        :return: Number of leading steps still valid, from 0 (none) to len(raws) (all).
        """
        return len(raws)


def action(name: str | Callable | None = None, *, doc: str = "",
           params: dict[str, dict[str, Any]] | None = None) -> Callable:
    """Mark a method as an abstract input.

    :param name: Input name, or the method itself when used as ``@action``. Defaults to the method name.
    :param doc: Input description. Defaults to the method docstring.
    :param params: Mapping from parameter names to class names and their values or zero-argument factories.
    :return: The marked method for bare ``@action``, or a decorator for the parenthesized form.
    """
    params = params or {}
    for p, classes in params.items():
        if not isinstance(classes, dict) or not classes:
            raise ValueError(f"parameter {p!r} needs a non-empty dict of value classes")
        bad = [c for c in classes if not isinstance(c, str) or not c.isidentifier()]
        if bad:
            raise ValueError(f"class names of {p!r} must be identifiers, got {bad}")

    def deco(fn: Callable) -> Callable:
        """Attach the abstract-input metadata.

        :param fn: Input mapper method to expose.
        :return: The same method with metadata attached.
        """
        label = name if isinstance(name, str) and name else fn.__name__
        setattr(fn, ACTION_ATTR, {"name": label, "doc": doc or (fn.__doc__ or "").strip(),
                                  "params": params})
        return fn

    return deco(name) if callable(name) else deco


def collect_actions(cls: type) -> dict[str, dict[str, Any]]:
    """Discover decorated methods and reject duplicate input names.

    :param cls: Input mapper class to inspect.
    :return: Metadata keyed by input name, with the method name, description, and parameter classes.
    """
    found: dict[str, dict[str, Any]] = {}
    for attr in dir(cls):
        meta = getattr(getattr(cls, attr, None), ACTION_ATTR, None)
        if meta is None:
            continue
        if meta["name"] in found:
            raise ValueError(f"duplicate action name {meta['name']!r}")
        found[meta["name"]] = {"method": attr, "doc": meta["doc"], "params": meta["params"]}
    return found


def concrete_values(params: dict[str, dict[str, Any]], chosen: dict[str, str],
                    overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """Resolve the selected classes, invoking value factories as needed.

    :param params: Declared classes for each parameter.
    :param chosen: Selected class for every declared parameter.
    :param overrides: Concrete values to use for selected parameters.
    :return: Concrete keyword arguments for one action call.
    """
    if set(chosen) != set(params):
        raise KeyError(f"expected a class for each of {sorted(params)}, got {sorted(chosen)}")
    overrides = overrides or {}
    unknown = set(overrides) - params.keys()
    if unknown:
        raise KeyError(f"unknown parameter overrides {sorted(unknown)}")
    out = {}
    for p, c in chosen.items():
        if c not in params[p]:
            raise KeyError(f"unknown class {c!r} of parameter {p!r}; classes: {list(params[p])}")
        if p in overrides:
            out[p] = overrides[p]
            continue
        v = params[p][c]
        out[p] = v() if callable(v) else v
    return out
