"""Output symbols for the Redis experiment: the kind of reply, with the text of an error.

`ok` (+OK), `queued` (+QUEUED), `val 1` (a bulk string), `nil`, `int N`, `error TEXT`, and for the one array reply,
EXEC: `array empty`, `array ok` (every element a normal reply) or `array with error`. The length and the elements of
an array are left out: they grow with the queue, and what the queued commands did shows in the later GET. `nil array`
is the EXEC of a transaction whose watched key changed.
"""


def abstract(raw):
    kind = raw["t"]
    if kind == "simple":
        return {"OK": "ok", "QUEUED": "queued"}.get(raw["v"], "simple " + raw["v"])
    if kind == "bulk":
        return "val " + raw["v"]
    if kind == "int":
        return f"int {raw['v']}"
    if kind == "error":
        return "error " + raw["v"]
    if kind == "nil":
        return "nil"
    if kind == "nil_array":
        return "nil array"
    if kind == "array":
        if not raw["v"]:
            return "array empty"
        return "array with error" if any(e["t"] == "error" for e in raw["v"]) else "array ok"
    return "unknown " + kind
