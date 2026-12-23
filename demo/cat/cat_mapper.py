import re


def esc(s):
    return s.encode("unicode_escape").decode("ascii")


def abstract(raw):
    # line numbers (cat -n/-b) are an unbounded counter: keep that a number is there, not which one
    out = re.sub(r"(?m)^ *\d+\t", "#\t", raw["out"])
    err = "ERR " if raw["err"] else ""
    rd = "" if raw["reader"] == "open" else "(reader gone) "
    if raw["stdin"] == "closed":
        return f"{err}{rd}stdin-closed exit={raw['exit']}"
    if raw["stdin"] in ("eof", "dead"):
        return f"{err}{rd}{raw['stdin']} exit={raw['exit']} out={esc(out)}"
    if raw["exit"] is not None:
        return f"{err}{rd}exited exit={raw['exit']}"
    return f"{err}{rd}out={esc(out)}" if out else f"{err}{rd}silent"
