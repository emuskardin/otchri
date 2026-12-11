"""Map MCP responses to stable project and learning outcomes."""

from typing import Any

from demo.bootstrapping.stdio import value

SUCCESS = {"load_adapter": "adapter_loaded", "set_mapper": "mapper_set", "get_hypothesis": "model_ready"}
ERRORS = {
    "NoAdapter": "no_adapter",
    "NoMapper": "no_mapper",
    "no learning job yet": "no_model",
    "no hypothesis yet": "no_model",
}


def abstract(raw: dict[str, Any]) -> str:
    """Keep the lifecycle outcome of a call.

    :param raw: Tool name and wire-format MCP result.
    :return: Stable lifecycle symbol.
    """
    tool, result = raw["tool"], raw["result"]
    if result.get("isError"):
        message = result["content"][0]["text"]
        for marker, symbol in ERRORS.items():
            if marker in message:
                return symbol
        raise ValueError(f"{tool}: {message}")
    if tool in SUCCESS:
        return SUCCESS[tool]
    body = value(result)
    if tool == "run_word" and body["status"] == "complete":
        return "explored_mapped" if "output" in body["steps"][0] else "explored_raw"
    if tool == "observations":
        return "has_evidence" if body["traces"] else "no_evidence"
    if tool == "learn" and body["status"] == "done":
        return "learned"
    raise ValueError(f"{tool} did not complete as expected: {body}")
