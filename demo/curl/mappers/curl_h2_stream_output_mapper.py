TERMINAL = {"DONE"}


def _sig_frames(frames):
    sig = []
    for f in frames or []:
        t = f.get("type")
        if t in ("GOAWAY", "RST_STREAM"):
            sig.append(f"{t}({f.get('error')})")
    return ",".join(sig)


def abstract(raw):
    ev = raw.get("event")
    if ev == "done":
        return "DONE"
    sig = _sig_frames(raw.get("frames"))
    if ev == "hung":
        return f"HUNG({sig})" if sig else "HUNG"
    if ev == "http1_fallback":
        rc = raw.get("exit_code")
        body = raw.get("body") or ""
        bflag = "body" if body else "empty"
        return f"H1_FALLBACK({rc},{bflag})"
    if ev == "exit":
        rc = raw.get("exit_code")
        body = raw.get("body") or ""
        bflag = "body" if body else "empty"
        return f"EXIT({rc},{bflag},{sig})" if sig else f"EXIT({rc},{bflag})"
    if ev == "reconnected":
        return f"RECONN({sig})" if sig else "RECONN"
    if ev == "alive":
        return f"ALIVE({sig})" if sig else "ALIVE"
    return f"UNK({ev})"
