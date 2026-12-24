"""Outcome kind of the call + the set of committed rows. Never the message text."""


def _kind(err):
    types = " ".join(err.get("types", [])).lower()
    msg = err.get("msg", "").lower()
    if "closed" in msg or "connectionexception" in types:
        return "closed"
    if "integrityerror" in types or "constraintexception" in types or "constraint" in msg:
        return "constraint"
    if "transactionexception" in types or "transaction" in msg:
        return "txn"
    return "other"


def abstract(raw):
    out = raw.get("outcome", {})
    outcome = "ok" if out.get("ok") else "err_" + _kind(out.get("error", {}))
    com = raw.get("committed", {})
    if "rows" in com:
        rows = "{" + ",".join(com["rows"]) + "}"
    else:
        rows = "locked" if "locked" in com.get("read_error", {}).get("msg", "").lower() else "read_err"
    return f"{outcome} {rows}"
