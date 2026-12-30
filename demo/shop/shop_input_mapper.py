import httpx
from otchri.input_mapper import InputMapper, action


def _obs(r):
    try:
        body = r.json()
    except Exception:
        body = r.text
    return {"status": r.status_code, "body": body}


class Shop(InputMapper):
    def setup(self):
        self.http = httpx.Client(base_url=self.config.get("base_url", "http://127.0.0.1:8765"), timeout=10)

    def reset(self):
        self.http.post("/__reset")
        self.token = None

    def _h(self):
        return {"authorization": f"Bearer {self.token}"} if self.token else {}

    @action(doc="log in as the test user", params={"pw": {"valid": "wonderland", "wrong": "nope"}})
    def login(self, pw):
        r = self.http.post("/api/login", json={"username": self.config.get("user", "alice"), "password": pw})
        o = _obs(r)
        if r.status_code == 200 and isinstance(o["body"], dict):
            tok = o["body"].get("token") or o["body"].get("access_token")
            if tok:
                self.token = tok  # keep old token on failure, like a real client
        return o

    @action(doc="log out (token is kept and reused afterwards)")
    def logout(self):
        return _obs(self.http.post("/api/logout", headers=self._h()))

    @action(doc="add an item to the cart", params={"qty": {"one": 1, "zero": 0, "negative": -1}})
    def add_item(self, qty):
        return _obs(self.http.post("/api/cart/items", headers=self._h(), json={"sku": "BOOK-1", "qty": qty}))

    @action(doc="checkout the cart into an order")
    def checkout(self):
        return _obs(self.http.post("/api/checkout", headers=self._h()))

    @action(doc="pay the current order")
    def pay(self):
        return _obs(self.http.post("/api/orders/current/pay", headers=self._h()))

    @action(doc="cancel the current order")
    def cancel(self):
        return _obs(self.http.post("/api/orders/current/cancel", headers=self._h()))

    @action(doc="confirm the current order")
    def confirm(self):
        return _obs(self.http.post("/api/orders/current/confirm", headers=self._h()))

    @action(doc="list orders")
    def orders(self):
        return _obs(self.http.get("/api/orders", headers=self._h()))
