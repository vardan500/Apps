"""User-facing block reply text, kept identical to api-py's inline pipeline.

Sourced from ``api-py/main.py`` so the workflow's block replies match the
existing ``/api/chat`` responses verbatim.
"""

from __future__ import annotations

# api-py/main.py:935
PROMPT_SAFETY_BLOCK_REPLY = "Your message was blocked by content safety policy."

# api-py/main.py:1045
RESPONSE_SAFETY_BLOCK_REPLY = "The model's response was blocked by content safety policy."


def content_filter_block_reply(code: str, message: str | None) -> str:
    """Mirror of api-py/main.py:994-997."""
    if message:
        return f"Your message was blocked by the model's content filter ({code}): {message}"
    return f"Your message was blocked by the model's content filter ({code})."
