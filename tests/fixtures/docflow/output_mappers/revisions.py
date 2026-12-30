"""Revisions level: the fine output mapper, and whether the text has revisions its review did not see (review_rev older
than rev). A relation, not the two numbers: both grow with every edit."""


def size(n):
    return "empty" if n == 0 else "short" if n <= 100 else "long"


def abstract(raw):
    body = raw["body"]
    if raw["status"] >= 400:
        return f"{raw['status']} {body['error']['code']}"
    doc = body["doc"]
    out = f"ok {doc['state']} {size(doc['size'])}"
    if "review_rev" in doc and doc["review_rev"] < doc["rev"]:
        out += " stale_review"
    if doc.get("published_size", doc["size"]) < doc["size"]:
        out += " truncated"
    return out
