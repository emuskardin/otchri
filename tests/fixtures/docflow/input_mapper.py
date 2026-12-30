"""Input mapper for DocFlow, shared by the first four abstraction levels.

The target runs inside the input mapper process: ``config["target"]`` is the path of ``target.py``, and
``config["revisions"]`` (default false) turns on the service's revisions, for the revisions level only: without them
responses show no rev or review_rev. alice and bob each have their own inputs (approve_bob, approve_alice); the text
of an edit is a parameter with three classes. The edits send no revision, so the service checks none. The levels
differ in their output mapper, their alphabet, how the classes of ``edit`` are grouped and the revisions setting,
never in
this file. input_mapper_coauthors.py is its later version for the fifth level.
"""

import importlib.util

from otchri.input_mapper import InputMapper, action

SHORT = "Quarterly report: revenue up 4%."
LONG = ("Quarterly report: revenue up 4%, costs down 2%, two new customers in the north region, "
        "hiring plan unchanged for the next quarter.")


class DocFlowInputMapper(InputMapper):
    def setup(self):
        spec = importlib.util.spec_from_file_location("docflow_target", self.config["target"])
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.service = module.DocFlow(revisions=self.config.get("revisions", False))

    def reset(self):
        self.service.reset()

    @action(doc="alice replaces the document's text", params={"text": {"short": SHORT, "long": LONG, "empty": ""}})
    def edit(self, text):
        return self.service.edit("alice", text)

    @action(doc="alice submits the document for review")
    def submit(self):
        return self.service.submit("alice")

    @action(doc="bob (the reviewer) approves the document")
    def approve_bob(self):
        return self.service.review("bob", "approved")

    @action(doc="alice (the author) tries to approve her own document")
    def approve_alice(self):
        return self.service.review("alice", "approved")

    @action(doc="bob (the reviewer) rejects the document")
    def reject(self):
        return self.service.review("bob", "rejected")

    @action(doc="alice withdraws the document from review")
    def withdraw(self):
        return self.service.withdraw("alice")

    @action(doc="alice publishes the approved document")
    def publish(self):
        return self.service.publish("alice")
