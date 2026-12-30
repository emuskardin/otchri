"""Output mapper: names of the messages the server sent in a step, without stateless ones."""

DROP = {"IGNORE", "DEBUG", "EXT_INFO", "CH_WINDOW_ADJUST"}
TERMINAL = {"NO_CONN"}


def abstract(raw):
    if raw.get("before"):
        return "NO_CONN"
    names = []
    for m in raw["msgs"]:
        n = m["name"]
        if n in DROP:
            continue
        if not names or names[-1] != n:  # echo may arrive in one or several CH_DATA packets
            names.append(n)
    if names:
        return "+".join(names)
    return "NO_CONN" if raw["closed"] else "NO_RESP"
