TERMINAL = {"DONE"}


def abstract(raw):
    ev = raw.get("event")
    if ev == "done":
        return "DONE"
    if ev == "exit":
        rc = raw.get("exit_code")
        saved = raw.get("saved")
        if saved == "hello":
            body = "hello"
        elif saved == "hel":
            body = "TRUNC(hel)"
        elif saved == "":
            body = "empty"
        else:
            body = f"other({saved})"
        return f"EXIT:{rc}:{body}"
    if ev == "request":
        req = raw["request"]
        method = req["method"]
        body = "body" if req.get("body_len", 0) > 0 else "nobody"
        conn = "reused" if req.get("reused_conn") else "new"
        return f"REQ:{method}:{body}:{conn}"
    return f"ERR:{ev}"
