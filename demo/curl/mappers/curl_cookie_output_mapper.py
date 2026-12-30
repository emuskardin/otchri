def abstract(raw):
    if raw.get("exit_code") != 0:
        return f"ERR({raw.get('exit_code')})"
    sent = raw.get("sent") or {}
    cookie = sent.get("cookie")
    if not cookie:
        return "NO_COOKIE"
    # Sort cookie pairs if needed? Wait: preserve exact order curl sends, since order is part of RFC 6265!
    return f"COOKIE({cookie})"
