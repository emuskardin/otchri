"""Input mapper for DocFlow with the co-author carol, for the co-authors level.

A later version of input_mapper.py with revisions on, loaded with ``same_as``: the service always has revisions here
(``config["revisions"]`` is not read), the same inputs, and two more for carol, ``edit_carol`` and
``read_carol``, with her own text. Each author is a client that remembers the revision it last saw, taken from every
document view it gets back, and sends it with its edits; ``reset`` reads the initial revision for both. bob's
responses are his own and change neither author's revision. alice on her own always sends the current revision, so
the inputs of input_mapper.py answer as they did there.
"""

import importlib.util

from otchri.input_mapper import InputMapper, action

SHORT = "Quarterly report: revenue up 4%."
LONG = ("Quarterly report: revenue up 4%, costs down 2%, two new customers in the north region, "
        "hiring plan unchanged for the next quarter.")
CAROL = "Quarterly report: revenue up 5%, per the final ledger."


class DocFlowCoauthorsInputMapper(InputMapper):
    def setup(self):
        spec = importlib.util.spec_from_file_location("docflow_target", self.config["target"])
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.service = module.DocFlow(revisions=True)

    def reset(self):
        self.service.reset()
        self.seen = {user: self.service.read(user)["body"]["doc"]["rev"] for user in ("alice", "carol")}

    def _seen_by(self, user, raw):
        """Remember the revision a successful response showed the user.

        :param user: The author who sent the request.
        :param raw: The response.
        :return: The response, unchanged.
        """
        doc = raw["body"].get("doc")
        if doc is not None:
            self.seen[user] = doc["rev"]
        return raw

    @action(doc="alice replaces the document's text, based on the revision she last saw",
            params={"text": {"short": SHORT, "long": LONG, "empty": ""}})
    def edit(self, text):
        return self._seen_by("alice", self.service.edit("alice", text, self.seen["alice"]))

    @action(doc="alice submits the document for review")
    def submit(self):
        return self._seen_by("alice", self.service.submit("alice"))

    @action(doc="bob (the reviewer) approves the document")
    def approve_bob(self):
        return self.service.review("bob", "approved")

    @action(doc="alice (the author) tries to approve her own document")
    def approve_alice(self):
        return self._seen_by("alice", self.service.review("alice", "approved"))

    @action(doc="bob (the reviewer) rejects the document")
    def reject(self):
        return self.service.review("bob", "rejected")

    @action(doc="alice withdraws the document from review")
    def withdraw(self):
        return self._seen_by("alice", self.service.withdraw("alice"))

    @action(doc="alice publishes the approved document")
    def publish(self):
        return self._seen_by("alice", self.service.publish("alice"))

    @action(doc="carol (co-author) replaces the text with hers, based on the revision she last saw")
    def edit_carol(self):
        return self._seen_by("carol", self.service.edit("carol", CAROL, self.seen["carol"]))

    @action(doc="carol reads the document")
    def read_carol(self):
        return self._seen_by("carol", self.service.read("carol"))
