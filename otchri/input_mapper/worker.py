"""Worker process for an agent-written input mapper or output mapper.

Protocol: one JSON request per line on stdin, one JSON response per line on a private copy of the original
stdout. Prints from either plugin go to stderr, so they cannot corrupt the protocol.

Input mapper workers: {"op": "load", "path": ..., "config": {...}, "worker": i} | {"op": "reset"}
                 | {"op": "step", "input": name, "params": {param: class name}, "values": {param: value}}
                 | {"op": "sample", "input": name, "param": param, "class": class name}  -> {"value", "fresh"}
                 | {"op": "reusable", "traces": [[raw, ...], ...]}  -> reusable prefix length per trace
Output mapper workers:  {"op": "load_output_mapper", "path": ...} | {"op": "map", "raws": [...]}  -> one symbol
(str) per raw
Both:            {"op": "ping"} | {"op": "shutdown"}
Responses: {"ok": true, "result": ...} | {"ok": false, "kind": "worker_error"|"protocol_error", "error": ...,
           "traceback": ..., "input_mapper_code": true when Python itself raised it on a line of the input mapper file}
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import os
import sys
import traceback
from typing import Any

from otchri.input_mapper import InputMapper, collect_actions, concrete_values


class _State:
    input_mapper: InputMapper | None = None
    actions: dict[str, dict[str, str]] = {}
    output_mapper: Any = None
    path: str | None = None  # the input mapper file, to tell its own failures from the target's


def _import(path: str, name: str):
    """Execute a plugin module from a Python source file.

    :param path: Path to the plugin snapshot.
    :param name: Module name used for the load.
    :return: Loaded Python module.
    """
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot import {path}")
    module = importlib.util.module_from_spec(spec)
    previous = sys.modules.get(name)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        if previous is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = previous
        raise
    return module


def _load_output_mapper(path: str) -> dict[str, Any]:
    """Load and register an output mapper.

    :param path: Path to the output mapper snapshot.
    :return: Output mapper function name and declared terminal symbols.
    """
    module = _import(path, "otchri_user_output_mapper")
    fn = getattr(module, "abstract", None)
    if not callable(fn):
        raise ValueError("the output mapper file must define a function abstract(raw) -> str")
    terminal = getattr(module, "TERMINAL", ())
    if not isinstance(terminal, str):
        terminal = list(terminal)
    if isinstance(terminal, str) or not all(isinstance(t, str) for t in terminal):
        raise TypeError("TERMINAL must be a set of output symbols (str)")
    _State.output_mapper = fn
    return {"output_mapper": "abstract", "terminal": sorted(terminal)}


def _map(raws: list[Any]) -> list[str]:
    """Run the loaded output mapper and validate its results.

    :param raws: Raw observations to abstract.
    :return: Output mapper symbols in observation order.
    """
    out = []
    for i, raw in enumerate(raws):
        try:
            sym = _State.output_mapper(raw)
        except Exception as exc:
            raise RuntimeError(f"abstract() failed on raw #{i}: {type(exc).__name__}: {exc}") from exc
        if not isinstance(sym, str):
            raise TypeError(f"abstract() must return str, got {type(sym).__name__} for raw #{i}")
        out.append(sym)
    return out


def _input_mapper_class(module: Any) -> type[InputMapper]:
    """:return: The one InputMapper subclass that a module defines itself."""
    classes = []
    for obj in vars(module).values():
        if not inspect.isclass(obj) or not issubclass(obj, InputMapper):
            continue
        if obj is not InputMapper and obj.__module__ == module.__name__:  # not one it imported
            classes.append(obj)
    if len(classes) != 1:
        raise ValueError(f"the input mapper file must define exactly one InputMapper subclass, found {len(classes)}")
    return classes[0]


def _load(path: str, config: dict[str, Any], worker: int = 0) -> dict[str, Any]:
    """Start an input mapper and publish it after setup succeeds.

    :param path: Path to the input mapper snapshot.
    :param config: Configuration for the input mapper instance.
    :param worker: Zero-based worker index.
    :return: Input mapper class name, inputs, and parameter classes.
    """
    _State.path = path
    input_mapper_class = _input_mapper_class(_import(path, "otchri_user_input_mapper"))
    actions = collect_actions(input_mapper_class)
    if not actions:
        raise ValueError("the input mapper defines no @action methods")
    input_mapper = input_mapper_class(config)
    input_mapper.worker = worker  # set here too, in case the input mapper overrides __init__
    input_mapper.setup()
    _State.input_mapper = input_mapper
    _State.actions = actions
    params = {}
    for name, action in actions.items():
        if action["params"]:
            params[name] = {param: list(classes) for param, classes in action["params"].items()}
    return {
        "input_mapper": input_mapper_class.__name__,
        "inputs": {name: action["doc"] for name, action in actions.items()},
        "params": params,
        "reusable_prefix": input_mapper_class.reusable_prefix is not InputMapper.reusable_prefix,
    }


def _sample(name: str, param: str, cls: str) -> dict[str, Any]:
    """Draw one concrete value of a parameter class.

    :param name: Input mapper input name.
    :param param: Parameter of that input.
    :param cls: Class of that parameter.
    :return: The value, and whether the class makes a fresh one each time (a factory).
    """
    if name not in _State.actions:
        raise KeyError(f"unknown input {name!r}")
    classes = _State.actions[name]["params"].get(param)
    if classes is None or cls not in classes:
        raise KeyError(f"{name!r} has no class {cls!r} of parameter {param!r}")
    value = classes[cls]
    fresh = callable(value)
    value = value() if fresh else value
    json.dumps(value)  # values travel as JSON: a class value that cannot is reported here
    return {"value": value, "fresh": fresh}


def _handle(req: dict[str, Any]) -> Any:
    """Dispatch a plugin request.

    :param req: Decoded request and its operation-specific arguments.
    :return: Operation result to send to the host.
    """
    op = req.get("op")
    if op == "ping":
        return "pong"
    if op == "load":
        return _load(req["path"], req.get("config") or {}, int(req.get("worker", 0)))
    if op == "load_output_mapper":
        return _load_output_mapper(req["path"])
    if op == "map":
        if _State.output_mapper is None:
            raise RuntimeError("no output mapper loaded")
        return _map(req["raws"])
    if _State.input_mapper is None:
        raise RuntimeError("no input mapper loaded")
    if op == "reset":
        _State.input_mapper.reset()
        return None
    if op == "reusable":
        return [max(0, min(int(_State.input_mapper.reusable_prefix(list(raws))), len(raws))) for raws in req["traces"]]
    if op == "sample":
        return _sample(req["input"], req["param"], req["class"])
    if op == "step":
        name = req["input"]
        if name not in _State.actions:
            raise KeyError(f"unknown input {name!r}")
        act = _State.actions[name]
        kwargs = concrete_values(act["params"], req.get("params") or {}, req.get("values"))
        raw = getattr(_State.input_mapper, act["method"])(**kwargs)
        json.dumps(raw)  # raw observations must be JSON-serializable: fail here, inside the input mapper's error
        return raw
    raise ValueError(f"unknown op {op!r}")


def _raised_by_input_mapper_code(exc: BaseException) -> bool:
    """Whether Python itself raised the exception on a line of the input mapper file, as for ``1 + "x"``.

    An exception from the target, a library, or a ``raise`` or ``assert`` the input mapper wrote (its way to report a
    target that failed) is not.

    :param exc: The exception an input mapper call raised.
    :return: True for a failure of the input mapper's own code.
    """
    frames = traceback.extract_tb(exc.__traceback__)
    if not frames or _State.path is None:
        return False
    last = frames[-1]
    if os.path.realpath(last.filename) != os.path.realpath(_State.path):
        return False
    return not (last.line or "").lstrip().startswith(("raise", "assert"))


def main() -> None:
    """Serve the line protocol and redirect plugin stdout to stderr.

    :return: None.
    """
    proto = os.fdopen(os.dup(1), "w", buffering=1)
    os.dup2(2, 1)  # anything the input mapper writes to stdout lands on stderr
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
                if _State.input_mapper is not None:
                    try:
                        _State.input_mapper.teardown()
                    except Exception:  # noqa: BLE001 - shutting down regardless
                        traceback.print_exc()
                proto.write(json.dumps({"ok": True, "result": None}) + "\n")
                return
            try:
                resp = {"ok": True, "result": _handle(req)}
            except Exception as exc:  # noqa: BLE001 - report the failure to the host before serving the next request
                resp = {"ok": False, "kind": "worker_error", "error": f"{type(exc).__name__}: {exc}",
                        "traceback": traceback.format_exc(limit=8)}
                if _raised_by_input_mapper_code(exc):
                    resp["input_mapper_code"] = True
        proto.write(json.dumps(resp) + "\n")


if __name__ == "__main__":
    main()
