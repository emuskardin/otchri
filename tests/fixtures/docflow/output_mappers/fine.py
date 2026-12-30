"""Fine level: on success the document's state and the size class of its text, and whether the published copy is
shorter than the text; on error the status and the error code."""


def size(n):
    return "empty" if n == 0 else "short" if n <= 100 else "long"


def abstract(raw):
    body = raw["body"]
    if raw["status"] >= 400:
        return f"{raw['status']} {body['error']['code']}"
    doc = body["doc"]
    out = f"ok {doc['state']} {size(doc['size'])}"
    if doc.get("published_size", doc["size"]) < doc["size"]:
        out += " truncated"
    return out
