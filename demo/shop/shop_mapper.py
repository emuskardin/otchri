def _sign(x):
    if x is None:
        return "?"
    return "pos" if x > 0 else ("zero" if x == 0 else "neg")


def abstract(raw):
    s = raw.get("status")
    b = raw.get("body")
    if not isinstance(b, dict):
        return f"{s}"
    if isinstance(b.get("error"), dict):
        return f"{s} {b['error'].get('code')}"
    if "token" in b:
        return f"{s} token"
    if "signed_out" in b:
        return f"{s} signed_out"
    if "cart" in b:
        return f"{s} cart:{_sign(b['cart'].get('subtotal'))}"
    if "orders" in b:
        return f"{s} orders:{'some' if b['orders'] else 'none'}"
    if "order" in b:
        o = b["order"]
        extra = ""
        if "payment" in b:
            extra = " captured" if (b["payment"] or {}).get("captured") else " uncaptured"
        return f"{s} {o.get('status')}{extra}"
    return f"{s} ok"
