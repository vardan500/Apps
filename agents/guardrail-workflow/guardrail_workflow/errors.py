"""Workflow error types surfaced across the service seam."""

from __future__ import annotations


class ContentFilterBlocked(Exception):
    """A Foundry content-filter rejection the model router recognized.

    The :class:`ModelRouter` adapter raises this (instead of letting a raw
    transport error propagate) when the underlying call was rejected by the
    model's content filter — mirroring api-py's ``_content_filter_detail``,
    which turns such a 400 into a friendly 200 block reply. Any *other* error
    should propagate so the caller can surface a 502.
    """

    def __init__(self, summary: str, user_message: str) -> None:
        super().__init__(summary)
        self.summary = summary
        self.user_message = user_message
