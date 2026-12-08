"""Worker process that hosts one agent-written adapter.

Protocol: one JSON request per line on stdin, one JSON response per line on a private copy of the original
stdout. The adapter's own prints go to stderr, so they cannot corrupt the protocol.

Adapter workers: {"op": "load", "path": ..., "config": {...}, "worker": i} | {"op": "reset"}
                 | {"op": "step", "input": name, "params": {param: class name}}
Mapper workers:  {"op": "load_mapper", "path": ...} | {"op": "map", "raws": [...]}  -> one symbol (str) per raw
Both:            {"op": "ping"} | {"op": "shutdown"}
Responses: {"ok": true, "result": ...} | {"ok": false, "kind": "adapter_error"|"protocol_error", "error": ...,
           "traceback": ...}
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import os
import sys
import traceback
from typing import Any

from otchri.adapter import Adapter, collect_actions, concrete_values


class _State:
    adapter: Adapter | None = None
    actions: dict[str, dict[str, str]] = {}
    mapper: Any = None


def _import(path: str, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot import {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_mapper(path: str) -> dict[str, Any]:
    module = _import(path, "otchri_user_mapper")
    fn = getattr(module, "abstract", None)
    if not callable(fn):
        raise ValueError("the mapper file must define a function abstract(raw) -> str")
    terminal = getattr(module, "TERMINAL", ())
    if isinstance(terminal, str) or not all(isinstance(t, str) for t in terminal):
        raise TypeError("TERMINAL must be a set of output symbols (str)")
    _State.mapper = fn
    return {"mapper": "abstract", "terminal": sorted(terminal)}


def _map(raws: list[Any]) -> list[str]:
    out = []
    for i, raw in enumerate(raws):
        try:
            sym = _State.mapper(raw)
        except Exception as exc:
            raise RuntimeError(f"abstract() failed on raw #{i}: {type(exc).__name__}: {exc}") from exc
        if not isinstance(sym, str):
            raise TypeError(f"abstract() must return str, got {type(sym).__name__} for raw #{i}")
        out.append(sym)
    return out


def _load(path: str, config: dict[str, Any], worker: int = 0) -> dict[str, Any]:
    module = _import(path, "otchri_user_adapter")
    classes = [
        obj for obj in vars(module).values()
        if inspect.isclass(obj) and issubclass(obj, Adapter) and obj is not Adapter
        and obj.__module__ == module.__name__
    ]
    if len(classes) != 1:
        raise ValueError(f"the adapter file must define exactly one Adapter subclass, found {len(classes)}")
    actions = collect_actions(classes[0])
    if not actions:
        raise ValueError("the adapter defines no @action methods")
    _State.adapter = classes[0](config)
    _State.adapter.worker = worker  # set here too, in case the adapter overrides __init__
    _State.actions = actions
    _State.adapter.setup()
    return {"adapter": classes[0].__name__, "inputs": {k: v["doc"] for k, v in actions.items()},
            "params": {k: {p: list(cs) for p, cs in v["params"].items()} for k, v in actions.items() if v["params"]}}


def _handle(req: dict[str, Any]) -> Any:
    op = req.get("op")
    if op == "ping":
        return "pong"
    if op == "load":
        return _load(req["path"], req.get("config") or {}, int(req.get("worker", 0)))
    if op == "load_mapper":
        return _load_mapper(req["path"])
    if op == "map":
        if _State.mapper is None:
            raise RuntimeError("no mapper loaded")
        return _map(req["raws"])
    if _State.adapter is None:
        raise RuntimeError("no adapter loaded")
    if op == "reset":
        _State.adapter.reset()
        return None
    if op == "step":
        name = req["input"]
        if name not in _State.actions:
            raise KeyError(f"unknown input {name!r}")
        act = _State.actions[name]
        kwargs = concrete_values(act["params"], req.get("params") or {})
        raw = getattr(_State.adapter, act["method"])(**kwargs)
        json.dumps(raw)  # raw observations must be JSON-serializable: fail here, inside the adapter's error
        return raw
    raise ValueError(f"unknown op {op!r}")


def main() -> None:
    proto = os.fdopen(os.dup(1), "w", buffering=1)
    os.dup2(2, 1)  # anything the adapter writes to stdout lands on stderr
    sys.stdout = sys.stderr
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = {"ok": False, "kind": "protocol_error", "error": str(exc)}
        else:
            if req.get("op") == "shutdown":
                if _State.adapter is not None:
                    try:
                        _State.adapter.teardown()
                    except Exception:  # noqa: BLE001 - shutting down regardless
                        traceback.print_exc()
                proto.write(json.dumps({"ok": True, "result": None}) + "\n")
                return
            try:
                resp = {"ok": True, "result": _handle(req)}
            except Exception as exc:  # noqa: BLE001 - every adapter failure is reported, never fatal
                resp = {"ok": False, "kind": "adapter_error", "error": f"{type(exc).__name__}: {exc}",
                        "traceback": traceback.format_exc(limit=8)}
        proto.write(json.dumps(resp) + "\n")


if __name__ == "__main__":
    main()
