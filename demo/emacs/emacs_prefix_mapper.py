"""Output symbols for the key-prefix experiment: C-x, C-c, C-g and the key a, in a read-only *scratch*.

The buffer is read-only, so text, point and mark never change: what is left is the prefix machine itself.
Shown: the key sequence that is pending (`C-x`, `C-x a`, `C-c C-x`: read from Emacs's own record, not from the echo
area, which shows it only if nothing interrupts a timer), otherwise the echo area message (`Quit`, ...).
Every `<keys> is undefined` becomes `undefined`: the message repeats the whole typed sequence, so its variety grows
with the key history (41 distinct outputs in a first attempt), and the prefix before it is already in the state.
"""

TERMINAL = {"emacs exited (status 0)"}


def abstract(raw):
    if not raw["alive"]:
        return f"emacs exited (status {raw['exit']})"
    if raw["pending"]:
        return f"pending {raw['pending']}"
    msg = raw["msg"] or "-"
    return "undefined" if msg.endswith(" is undefined") else msg
