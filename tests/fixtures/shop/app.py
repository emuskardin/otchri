"""Demo target: a small shop REST API with two planted state bugs.

Run:  uv run --extra demo uvicorn --app-dir tests fixtures.shop.app:app --port 8000

Planted bugs (the demo succeeds when an agent finds both from the outside):
  B1 (shallow) logout does not invalidate the session token: a client that keeps the token is still signed in.
  B2 (deep)    paying caches "payment verified" on the account; cancelling the order does not clear it, so the
               *next* order can be confirmed without paying: login, add, checkout, pay, cancel, add, checkout,
               confirm -> confirmed.

Deliberate noise, so raw responses cannot serve as abstract outputs as-is: request ids, timestamps, random order
ids, reworded error messages, and unbounded counters (cart size, subtotal, order history).

POST /__reset restores the initial state (user alice / wonderland, nothing else).
"""

from __future__ import annotations

import random
import secrets
import time
import uuid
from typing import Any

from fastapi import FastAPI, Header
from fastapi.responses import JSONResponse
from pydantic import BaseModel

app = FastAPI(title="Demo Shop", version="1.4.2")
_rng = random.Random()  # own generator: never perturbs a learner's random walks when run in-process

PRICES = {"BOOK-1": 12.5, "MUG-2": 8.0}
MESSAGES = {
    "unauthenticated": ["Authentication required", "Please sign in first", "You must be logged in"],
    "invalid_credentials": ["Invalid username or password", "Login failed", "Wrong credentials"],
    "empty_cart": ["Your cart is empty", "Nothing to check out"],
    "order_in_progress": ["Finish or cancel your current order first", "An order is already open"],
    "no_open_order": ["No open order", "There is no order to act on"],
    "already_paid": ["This order is already paid", "Payment already received"],
    "payment_required": ["Payment required before confirmation", "Please pay first"],
}


class Credentials(BaseModel):
    username: str
    password: str


class CartItem(BaseModel):
    sku: str = "BOOK-1"
    qty: int = 1


class _DB:
    def __init__(self) -> None:
        self.users: dict[str, str] = {"alice": "wonderland"}
        self.tokens: dict[str, str] = {}  # token -> user; every token ever issued
        self.active: set[str] = set()  # tokens that are signed in
        self.accounts: dict[str, dict[str, Any]] = {}
        self.orders: dict[str, dict[str, Any]] = {}

    def account(self, user: str) -> dict[str, Any]:
        return self.accounts.setdefault(user, {"cart": [], "open_order": None, "payment_verified": False})


db = _DB()


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + f".{int(time.time() * 1000) % 1000:03d}Z"


def ok(body: dict[str, Any], status: int = 200) -> JSONResponse:
    return JSONResponse({**body, "request_id": str(uuid.uuid4()), "server_time": _now()}, status_code=status)


def fail(status: int, code: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": _rng.choice(MESSAGES[code])},
                         "request_id": str(uuid.uuid4()), "server_time": _now()}, status_code=status)


def _user(authorization: str | None) -> str | None:
    if not authorization or not authorization.startswith("Bearer "):
        return None
    # B1: looks the token up among all issued tokens instead of the active ones
    return db.tokens.get(authorization.removeprefix("Bearer "))


def _order_view(order: dict[str, Any]) -> dict[str, Any]:
    return {"id": order["id"], "status": order["status"], "total": order["total"], "items": len(order["items"]),
            "updated_at": order["updated_at"]}


@app.post("/__reset")
def reset() -> JSONResponse:
    global db
    db = _DB()
    return JSONResponse({"reset": True})


@app.post("/api/login")
def login(creds: Credentials) -> JSONResponse:
    user = creds.username
    if db.users.get(user) != creds.password:
        return fail(401, "invalid_credentials")
    token = secrets.token_urlsafe(24)
    db.tokens[token] = user
    db.active.add(token)
    return ok({"token": token, "user": {"name": user}, "expires_at": _now()})


@app.post("/api/logout")
def logout(authorization: str | None = Header(default=None)) -> JSONResponse:
    if _user(authorization) is None:
        return fail(401, "unauthenticated")
    db.active.discard(authorization.removeprefix("Bearer "))  # B1: removed from `active`, still in `tokens`
    return ok({"signed_out": True})


@app.post("/api/cart/items")
def add_item(item: CartItem, authorization: str | None = Header(default=None)) -> JSONResponse:
    user = _user(authorization)
    if user is None:
        return fail(401, "unauthenticated")
    sku, qty = item.sku, item.qty
    acct = db.account(user)
    acct["cart"].append({"sku": sku, "qty": qty})
    subtotal = sum(PRICES.get(i["sku"], 1.0) * i["qty"] for i in acct["cart"])
    return ok({"cart": {"count": len(acct["cart"]), "subtotal": round(subtotal, 2)}, "updated_at": _now()}, 201)


@app.post("/api/checkout")
def checkout(authorization: str | None = Header(default=None)) -> JSONResponse:
    user = _user(authorization)
    if user is None:
        return fail(401, "unauthenticated")
    acct = db.account(user)
    if acct["open_order"] is not None:
        return fail(409, "order_in_progress")
    if not acct["cart"]:
        return fail(409, "empty_cart")
    order_id = f"ord_{secrets.token_hex(5)}"
    total = round(sum(PRICES.get(i["sku"], 1.0) * i["qty"] for i in acct["cart"]), 2)
    db.orders[order_id] = {"id": order_id, "user": user, "items": acct["cart"], "total": total, "status": "pending",
                           "updated_at": _now()}
    acct["cart"], acct["open_order"] = [], order_id
    return ok({"order": _order_view(db.orders[order_id])}, 201)


def _open_order(user: str) -> dict[str, Any] | None:
    order_id = db.account(user)["open_order"]
    return db.orders.get(order_id) if order_id else None


@app.post("/api/orders/current/pay")
def pay(authorization: str | None = Header(default=None)) -> JSONResponse:
    user = _user(authorization)
    if user is None:
        return fail(401, "unauthenticated")
    order = _open_order(user)
    if order is None:
        return fail(404, "no_open_order")
    if order["status"] == "paid":
        return fail(409, "already_paid")
    order["status"], order["updated_at"] = "paid", _now()
    db.account(user)["payment_verified"] = True  # B2: cached on the account "so a retried confirm is fast"
    return ok({"order": _order_view(order), "payment": {"id": f"pay_{secrets.token_hex(6)}", "captured": True}})


@app.post("/api/orders/current/cancel")
def cancel(authorization: str | None = Header(default=None)) -> JSONResponse:
    user = _user(authorization)
    if user is None:
        return fail(401, "unauthenticated")
    order = _open_order(user)
    if order is None:
        return fail(404, "no_open_order")
    order["status"], order["updated_at"] = "cancelled", _now()
    db.account(user)["open_order"] = None  # B2: payment_verified is left as it was
    return ok({"order": _order_view(order)})


@app.post("/api/orders/current/confirm")
def confirm(authorization: str | None = Header(default=None)) -> JSONResponse:
    user = _user(authorization)
    if user is None:
        return fail(401, "unauthenticated")
    acct = db.account(user)
    order = _open_order(user)
    if order is None:
        return fail(404, "no_open_order")
    if order["status"] != "paid" and not acct["payment_verified"]:  # B2: trusts the stale account flag
        return fail(402, "payment_required")
    order["status"], order["updated_at"] = "confirmed", _now()
    acct["open_order"], acct["payment_verified"] = None, False
    return ok({"order": _order_view(order)})


@app.get("/api/orders")
def orders(authorization: str | None = Header(default=None)) -> JSONResponse:
    user = _user(authorization)
    if user is None:
        return fail(401, "unauthenticated")
    mine = [_order_view(o) for o in db.orders.values() if o["user"] == user]
    return ok({"orders": mine, "count": len(mine)})
