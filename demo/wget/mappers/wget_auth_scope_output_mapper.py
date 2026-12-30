TERMINAL = {"DONE"}


def abstract(raw):
    ev = raw.get("event")
    if ev == "done":
        return "DONE"
    if ev == "exit":
        return f"EXIT:{raw.get('exit_code')}"
    if ev == "request":
        req = raw["request"]
        ep = req["endpoint"]
        path = req["path"]
        area = "priv" if path.startswith("/private/") else "other"
        auth = req.get("auth_scheme") or "noauth"
        return f"REQ:{ep}:{area}:{auth}"
    return f"ERR:{ev}"
