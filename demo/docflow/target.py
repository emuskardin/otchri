"""DocFlow: a synthetic document review service, the system under test of the docflow demo.

One document, two users. alice is the author: she edits, submits, withdraws and publishes. bob is the reviewer: he
approves or rejects. The document moves draft -> in_review -> approved -> published; a rejection sends it to
rejected, from which an edit makes it a draft again.

Specification:
- edit(text): an empty text is refused (400 empty_text). Allowed in draft and rejected (the document becomes a
  draft); refused while in review or approved (409 locked) and once published (409 published).
- submit: a draft with content goes to review; an empty draft is refused (409 empty_doc), a rejected document needs
  an edit first (409 needs_changes), a document in review or approved is already submitted (409 already_submitted).
- approve, reject: only the reviewer (403 self_approval for the author), only in review (409 not_in_review).
- withdraw: from review or approved back to draft; otherwise 409 not_submitted.
- publish: only an approved document (409 not_approved); it publishes the full text.

Planted bugs:
- B1: an edit of an approved document is accepted and keeps the approval, so unreviewed text gets published.
- B2: submitting an approved document crashes (500 internal) instead of answering 409 already_submitted.
- B3: publishing truncates a text longer than 64 characters.

Pure Python, deterministic and finite-state, except for the request counter in every error message, which is not
part of the state and is not reset (as on a real server).
"""

from __future__ import annotations

from typing import Any

AUTHOR, REVIEWER = "alice", "bob"
PUBLISH_LIMIT = 64  # B3: the column the published copy is stored in


class DocFlow:
    def __init__(self):
        """Create the service with a fresh document.

        :return: None.
        """
        self.requests = 0  # a server-wide counter: reset() does not touch it
        self.reset()

    def reset(self) -> None:
        """Restore the initial document: an empty draft, nothing published.

        :return: None.
        """
        self.state, self.content, self.published = "draft", "", None

    # -- responses -----------------------------------------------------------------------------------------------
    def _doc(self) -> dict[str, Any]:
        """The document as every successful response shows it.

        :return: Status 200 and the document view.
        """
        doc = {"state": self.state, "size": len(self.content)}
        if self.published is not None:
            doc["published_size"] = len(self.published)
        return {"status": 200, "body": {"doc": doc}}

    def _error(self, status: int, code: str, message: str) -> dict[str, Any]:
        """An error response; its message names the request, as many servers' do.

        :param status: HTTP-like status code.
        :param code: Stable error code.
        :param message: Human-readable explanation.
        :return: The error response.
        """
        self.requests += 1
        return {"status": status, "body": {"error": {"code": code, "message": f"{message} (request {self.requests})"}}}

    # -- operations ----------------------------------------------------------------------------------------------
    def edit(self, user: str, text: str) -> dict[str, Any]:
        """Replace the document's text.

        :param user: Acting user.
        :param text: New text.
        :return: The response.
        """
        if user != AUTHOR:
            return self._error(403, "not_author", "only the author edits")
        if not text:
            return self._error(400, "empty_text", "text must not be empty")
        if self.state == "published":
            return self._error(409, "published", "the document is published")
        if self.state == "in_review":
            return self._error(409, "locked", "the document is under review")
        self.content = text
        if self.state != "approved":  # B1: an approved document should be locked, and stays approved instead
            self.state = "draft"
        return self._doc()

    def submit(self, user: str) -> dict[str, Any]:
        """Send the document to review.

        :param user: Acting user.
        :return: The response.
        """
        if self.state == "approved":  # B2: looks up the open review, which approval closed
            return {"status": 500, "body": {"error": {"code": "internal", "message": "KeyError: 'review'"}}}
        if self.state == "published":
            return self._error(409, "published", "the document is published")
        if self.state == "in_review":
            return self._error(409, "already_submitted", "the document is already in review")
        if self.state == "rejected":
            return self._error(409, "needs_changes", "edit the document before submitting it again")
        if not self.content:
            return self._error(409, "empty_doc", "the document is empty")
        self.state = "in_review"
        return self._doc()

    def review(self, user: str, verdict: str) -> dict[str, Any]:
        """Approve or reject the document under review.

        :param user: Acting user.
        :param verdict: "approved" or "rejected".
        :return: The response.
        """
        if user != REVIEWER:
            return self._error(403, "self_approval", "the author cannot review her own document")
        if self.state != "in_review":
            return self._error(409, "not_in_review", "the document is not under review")
        self.state = verdict
        return self._doc()

    def withdraw(self, user: str) -> dict[str, Any]:
        """Take the document back from review or approval.

        :param user: Acting user.
        :return: The response.
        """
        if self.state not in ("in_review", "approved"):
            return self._error(409, "not_submitted", "the document is not submitted")
        self.state = "draft"
        return self._doc()

    def publish(self, user: str) -> dict[str, Any]:
        """Publish the approved document.

        :param user: Acting user.
        :return: The response.
        """
        if self.state == "published":
            return self._error(409, "published", "the document is published")
        if self.state != "approved":
            return self._error(409, "not_approved", "the document is not approved")
        self.state, self.published = "published", self.content[:PUBLISH_LIMIT]  # B3: truncated
        return self._doc()
