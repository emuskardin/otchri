"""Shared mapper for both Git adapters: the coarse outcome of the action."""


def abstract(raw):
    return "ok" if raw.get("ok") else "fail"
