"""Output symbols for the isearch experiment (C-s, C-r, a, b, C-g, RET on the text "ab\\nab\\n").

While searching: direction, whether the search fails or has wrapped (read from the prompt: `Failing`, `Wrapped`,
`Overwrapped`), whether the search string is empty, and point. The search string itself is dropped: it grows
with every key. Outside a search: the echo area message and point. The input mapper sets
`search-nonincremental-instead` to nil: with it, `C-s RET` opens a minibuffer, whose contents grow, and the
first attempt had 121 distinct outputs, 81 of them for `ret`.
"""
import re


def abstract(raw):
    if not raw["alive"]:
        return f"emacs exited (status {raw['exit']})"
    if raw.get("timeout"):
        return "no answer"
    if raw["minibuffer"]:  # out of scope (its contents grow): one symbol, so that it shows if it is ever reached
        return "minibuffer open"
    if raw["isearch"]:
        status = re.match(r"(.*?)I-search", raw["msg"] or "")
        flags = status.group(1).strip().lower() if status else "?"
        direction = "fwd" if raw["isearch_forward"] else "bwd"
        string = "str" if raw["isearch_string"] else "empty"
        return f"isearch {direction} {flags or 'ok'} {string} pt={raw['point']}"
    return f"{raw['msg'] or '-'} pt={raw['point']}"
