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
        auth = req.get("auth_scheme") or "noauth"
        ref = "ref" if req.get("has_referer") else "noref"
        cookie = "sec" if req.get("cookie") and "sec=1" in req["cookie"] else "nocookie"
        return f"REQ:{ep}:{auth}:{ref}:{cookie}"
    return f"ERR:{ev}"
