TERMINAL = {"DONE"}


def abstract(raw):
    ev = raw.get("event")
    if ev == "done":
        return "DONE"
    if ev == "exit":
        return f"EXIT({raw.get('exit_code')})"
    if ev == "timeout":
        return "TIMEOUT"

    origin = f"{raw['host_name']}@{raw['server']}"
    method = raw["method"]
    body = "body" if raw.get("body") else "nobody"
    auth = raw.get("auth_scheme") or "noauth"
    if auth == "Digest":
        auth_raw = raw.get("auth_raw") or ""
        if 'nonce="fixednonce2"' in auth_raw:
            auth = "Digest(n2)"
        elif 'nonce="fixednonce1"' in auth_raw:
            auth = "Digest(n1)"
    referer = raw.get("referer") or ""
    if referer.startswith("https://"):
        ref = "ref_https"
    elif referer.startswith("http://"):
        ref = "ref_http"
    elif referer:
        ref = "ref_other"
    else:
        ref = "noref"
    cust = "cust" if raw.get("has_custom_hdr") else "nocust"
    return f"{method} {origin} {body} {auth} {ref} {cust}"
