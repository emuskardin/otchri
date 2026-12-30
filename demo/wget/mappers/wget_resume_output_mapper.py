def abstract(raw):
    if raw.get("server_error"):
        return f"SRV_ERR:{raw['server_error']}"
    rc = raw["exit_code"]
    st = raw.get("status_sent") or "none"
    content = raw.get("content")
    if content is None:
        state = "absent"
    elif raw.get("matches_expected"):
        state = "MATCH"
    else:
        state = f"MISMATCH({content})"
    return f"rc={rc}:{st}:{state}"
