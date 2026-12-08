"""Hand-written mapper for the demo shop: the M1 baseline an agent-written mapper is compared against.

Keeps what decides behavior (status, error code, order status) and drops the noise (ids, tokens, timestamps,
counters, message wording).
"""


def abstract(raw) -> str:
    status, body = raw["status"], raw["body"]
    if "error" in body:
        return f"{status} {body['error']['code']}"
    if "token" in body:
        return f"{status} token"
    if "order" in body:
        return f"{status} {body['order']['status']}"
    if "cart" in body:
        return f"{status} cart"
    if "orders" in body:
        return f"{status} orders"
    if body.get("signed_out"):
        return f"{status} signed_out"
    return str(status)
