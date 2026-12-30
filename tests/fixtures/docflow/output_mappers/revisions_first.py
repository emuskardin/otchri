"""Revisions level, first attempt: the fine output mapper, and how many revisions the text is ahead of its review.
The number
grows with every edit the review does not see, so the model needs a new state for each one; Otchri's counter check
says so and output_mappers/revisions.py keeps only whether the text is ahead."""


def size(n):
    return "empty" if n == 0 else "short" if n <= 100 else "long"


def abstract(raw):
    body = raw["body"]
    if raw["status"] >= 400:
        return f"{raw['status']} {body['error']['code']}"
    doc = body["doc"]
    out = f"ok {doc['state']} {size(doc['size'])}"
    if "review_rev" in doc and doc["rev"] > doc["review_rev"]:
        out += f" ahead_{doc['rev'] - doc['review_rev']}"
    if doc.get("published_size", doc["size"]) < doc["size"]:
        out += " truncated"
    return out
