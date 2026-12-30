"""Shared output mapper for both Git input mappers: the coarse outcome of the action."""


def abstract(raw):
    return "ok" if raw.get("ok") else "fail"
