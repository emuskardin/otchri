"""Coarse level: did the request succeed?"""


def abstract(raw):
    return "ok" if raw["status"] < 400 else "error"
