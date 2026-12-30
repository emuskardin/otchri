TERMINAL = {"DONE"}


def abstract(raw):
    ev = raw.get("event")
    if ev == "done":
        return "DONE"
    if ev == "exit":
        rc = raw.get("exit_code")
        saved = "saved" if raw.get("saved") == "ok" else ("empty" if raw.get("saved_len") == 0 else "other")
        return f"EXIT:{rc}:{saved}"
    if ev == "request":
        req = raw["request"]
        host = req["host"]
        method = req["method"]
        auth = req.get("auth_scheme") or "noauth"
        body = "body" if req.get("body_len", 0) > 0 else "nobody"
        return f"REQ:{host}:{method}:{auth}:{body}"
    return f"ERR:{ev}"
