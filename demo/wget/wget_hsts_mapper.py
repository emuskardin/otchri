def abstract(raw):
    if raw.get("server_error"):
        return f"SRV_ERR:{raw['server_error']}"
    tr = raw.get("transport") or "NONE"
    entries = raw.get("entries") or []
    if not entries:
        db = "empty"
    else:
        db = ",".join(f"{e['port_label']}:{e['max_age']}" for e in entries)
    return f"{tr}|db={db}"
