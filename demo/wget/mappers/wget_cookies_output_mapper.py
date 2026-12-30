def abstract(raw):
    if raw.get("server_error"):
        return f"SRV_ERR:{raw['server_error']}"
    sent = raw.get("cookie_sent") or "none"
    entries = raw.get("jar_entries") or []
    if not entries:
        jar = "empty"
    else:
        parts = [f"{e['name']}={e['value']}:{'S' if e['secure'] == 'TRUE' else 'P'}" for e in entries]
        jar = ",".join(parts)
    return f"sent={sent}|jar={jar}"
