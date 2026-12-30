TERMINAL = {"DONE"}


def abstract(raw):
    ev = raw.get("event")
    if ev == "done":
        return "DONE"
    if ev == "not_h1":
        return "NOT_H1"
    if ev == "not_h2":
        return "NOT_H2"
    if ev == "hung":
        return "HUNG"
    if ev == "exit":
        return f"EXIT({raw.get('exit_code')})"
    if ev == "upgraded_h2":
        return "UPGRADED_H2"
    if ev == "h2_request":
        return f"H2_REQ(reused={raw.get('reused_h2')})"
    if ev == "h1_request":
        if raw.get("method") == "PRI":
            return "H2_PREFACE"
        upg = raw.get("upgrade") or "none"
        return f"H1_REQ(upg={upg})"
    return f"UNK({ev})"
