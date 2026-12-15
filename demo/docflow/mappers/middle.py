"""Middle level: status and the stable error code."""


def abstract(raw):
    if raw["status"] < 400:
        return "ok"
    return f"{raw['status']} {raw['body']['error']['code']}"
