"""Middle level, first attempt: status and the error message. The message names the request, so this output mapper
keeps a
value that is new in every query; Otchri's determinism check says so and output_mappers/middle.py replaces it."""


def abstract(raw):
    if raw["status"] < 400:
        return "ok"
    return f"{raw['status']} {raw['body']['error']['message']}"
