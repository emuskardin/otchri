"""DocFlow: a synthetic document review service, the system under test of the DocFlow test.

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

With revisions (``DocFlow(revisions=True)``, the revisions and co-authors levels), the specification adds:
- carol is a co-author: she edits the text too (403 not_author for anyone but alice and carol). The reviewer may
  approve neither author's text (403 self_approval).
- Every successful response shows the document: its state, size (the text's length), rev (its revision number),
  review_rev (the revision of its review; while in review, approved, rejected or published) and published_size
  (the published copy's length; once published). A failure has an error code and a message.
- Revisions: the initial empty draft is revision 0; every accepted edit creates a new revision, rev + 1.
- edit(text, rev): rev is optional, the revision the edit is based on. When the state allows the edit and rev is
  given, it must be the current revision, otherwise 409 stale_rev and nothing changes. An edit without rev is not
  checked.
- submit: every submission opens a new review of the current revision: review_rev becomes rev.
- withdraw closes the review.
- read: anyone reads the document; it changes nothing.

Planted bugs:
- B1: an edit of an approved document is accepted and keeps the approval, so unreviewed text gets published.
- B2: submitting an approved document crashes (500 internal) instead of answering 409 already_submitted.
- B3: publishing truncates a text longer than 64 characters.
- B4 (with revisions): resubmitting a rejected and edited document reopens the old review, so review_rev names the
  rejected revision.
- B5 (with revisions): an edit of a rejected document skips the revision check, so an author with an old rev
  overwrites the newer text unseen.
- B6: publishing keeps only the first line of a text with a line break.

Pure Python, deterministic and finite-state, except for the request counter in every error message, which is not
part of the state and is not reset (as on a real server), and, with revisions, the revision number, which grows
with every edit. Without revisions the service answers as it did before revisions were added: no rev, no
review_rev, no carol.
"""

from __future__ import annotations

from typing import Any

AUTHORS, REVIEWER = ("alice", "carol"), "bob"
PUBLISH_LIMIT = 64  # B3: the column the published copy is stored in


class DocFlow:
    def __init__(self, revisions: bool = False):
        """Create the service with a fresh document.

        :param revisions: Whether the service has revisions and the co-author carol; without them responses show
            no rev or review_rev and edits check no revision.
        :return: None.
        """
        self.revisions = revisions
        self.authors = AUTHORS if revisions else AUTHORS[:1]
        self.requests = 0  # a server-wide counter: reset() does not touch it
        self.reset()

    def reset(self) -> None:
        """Restore the initial document: an empty draft at revision 0, no review, nothing published.

        :return: None.
        """
        self.state, self.content, self.published = "draft", "", None
        self.rev, self.review_rev = 0, None  # review_rev: the revision under review or reviewed, None without a review

    # -- responses -----------------------------------------------------------------------------------------------
    def _doc(self) -> dict[str, Any]:
        """The document as every successful response shows it.

        :return: Status 200 and the document view.
        """
        doc = {"state": self.state, "size": len(self.content)}
        if self.revisions:
            doc["rev"] = self.rev
        if self.revisions and self.state != "draft":  # a draft shows no review, even when one is still on file
            doc["review_rev"] = self.review_rev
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
    def read(self, user: str) -> dict[str, Any]:
        """Show the document.

        :param user: Acting user.
        :return: The response.
        """
        return self._doc()

    def edit(self, user: str, text: str, rev: int | None = None) -> dict[str, Any]:
        """Replace the document's text.

        :param user: Acting user.
        :param text: New text.
        :param rev: Revision the edit is based on, or None for an unchecked edit.
        :return: The response.
        """
        if user not in self.authors:
            message = "only the authors edit" if self.revisions else "only the author edits"
            return self._error(403, "not_author", message)
        if not text:
            return self._error(400, "empty_text", "text must not be empty")
        if self.state == "published":
            return self._error(409, "published", "the document is published")
        if self.state == "in_review":
            return self._error(409, "locked", "the document is under review")
        if self.state == "rejected":  # B5: reopening a rejected document does not check rev
            self.state = "draft"
        elif self.revisions and rev is not None and rev != self.rev:
            return self._error(409, "stale_rev", "the document has a newer revision")
        elif self.state != "approved":  # B1: an approved document should be locked, and stays approved instead
            self.state = "draft"
        self.content, self.rev = text, self.rev + 1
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
        if self.review_rev is None:  # B4: a review still on file from a rejection is reopened instead of a new one
            self.review_rev = self.rev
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
        """Take the document back from review or approval; the review is closed.

        :param user: Acting user.
        :return: The response.
        """
        if self.state not in ("in_review", "approved"):
            return self._error(409, "not_submitted", "the document is not submitted")
        self.state, self.review_rev = "draft", None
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
        first_line = self.content.splitlines()[0]  # B6: everything after a line break is lost
        self.state, self.published = "published", first_line[:PUBLISH_LIMIT]  # B3: truncated
        return self._doc()
