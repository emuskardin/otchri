"""Reference adapter for the demo shop: what we expect an agent to write, and the hand-made baseline.

The client behaves like a real one: it keeps the last token it was given and keeps sending it, even after logout.
That is what lets a learned model expose bug B1.
"""

import httpx

from otchri.adapter import Adapter, action


class ShopAdapter(Adapter):
    def setup(self):
        self.http = httpx.Client(base_url=self.config["base_url"], timeout=10)
        self.token = None

    def teardown(self):
        self.http.close()

    def reset(self):
        self.http.post("/__reset").raise_for_status()
        self.token = None

    def _call(self, method, path, json=None):
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        r = self.http.request(method, path, json=json, headers=headers)
        return {"status": r.status_code, "body": r.json()}

    @action(doc="log in as alice with the right password")
    def login(self):
        obs = self._call("POST", "/api/login", {"username": "alice", "password": "wonderland"})
        self.token = obs["body"].get("token", self.token)
        return obs

    @action(doc="log in as alice with a wrong password")
    def login_bad(self):
        return self._call("POST", "/api/login", {"username": "alice", "password": "nope"})

    @action(doc="log out (the client keeps its token)")
    def logout(self):
        return self._call("POST", "/api/logout")

    @action(doc="add one BOOK-1 to the cart")
    def add_item(self):
        return self._call("POST", "/api/cart/items", {"sku": "BOOK-1", "qty": 1})

    @action(doc="check out the cart into an order")
    def checkout(self):
        return self._call("POST", "/api/checkout")

    @action(doc="pay the open order")
    def pay(self):
        return self._call("POST", "/api/orders/current/pay")

    @action(doc="cancel the open order")
    def cancel(self):
        return self._call("POST", "/api/orders/current/cancel")

    @action(doc="confirm the open order")
    def confirm(self):
        return self._call("POST", "/api/orders/current/confirm")

    @action(doc="list my orders")
    def orders(self):
        return self._call("GET", "/api/orders")
