def abstract(raw):
    rc = raw.get("exit_code")
    hit = raw.get("hit")
    if rc != 0:
        # Distinguish TLS-attempt-on-HTTP-port vs other curl errors
        return f"ERR({rc})"
    if not hit:
        return "NO_HIT"
    return f"{hit['scheme'].upper()} {hit['host']}"
