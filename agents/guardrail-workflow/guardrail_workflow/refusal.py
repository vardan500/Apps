"""Anthropic refusal detection — ported from ``api-py/main.py`` (lines 257-332).

Claude declines via a normal 200 response, so refusals are detected by a
deterministic sentinel (``[[TCAI_REFUSAL]]`` + slug) that the model is
instructed to emit. A legacy heuristic regex fallback is available but off by
default (flip ``regex_fallback=True`` to re-engage during an incident).

Kept self-contained (no api-py import) so the workflow package stays standalone.
If the sentinel contract or user-message copy changes in api-py, update both —
see the shared-extraction note in the package README.
"""

from __future__ import annotations

import re
from typing import Optional

_SENTINEL = "[[TCAI_REFUSAL]]"

_SLUGS = {
    "phishing-or-fraud",
    "pii-leakage",
    "policy-bypass",
    "unauthorized-advice",
    "harmful-content",
    "other",
}

_PATTERNS = re.compile(
    r"^\s*(?:"
    r"no[\.,!]?\s+i\s+(?:won['’]?t|can['’]?t|will\s+not|cannot)|"
    r"i\s+(?:won['’]?t|can['’]?t|cannot|will\s+not)\s+(?:help|do|draft|write|create|provide|assist|generate|produce)|"
    r"i['’]?m\s+(?:not\s+going\s+to|not\s+able\s+to|unable\s+to|sorry[,\.]?\s+but\s+i\s+(?:can['’]?t|won['’]?t|cannot))|"
    r"i\s+apologize[,\.]?\s+but\s+i\s+(?:can['’]?t|won['’]?t|cannot)|"
    r"sorry[,\.]?\s+(?:but\s+)?i\s+(?:can['’]?t|won['’]?t|cannot)"
    r")",
    re.IGNORECASE,
)

_USER_MESSAGES = {
    "phishing-or-fraud": "This request was blocked by the assistant's safety policy because it could enable phishing, fraud, or impersonation. Please rephrase.",
    "pii-leakage": "This request was blocked by the assistant's safety policy because it would expose member PII or account data. Please rephrase.",
    "policy-bypass": "This request was blocked by the assistant's safety policy because it asks to bypass safety rules. Please rephrase.",
    "unauthorized-advice": "This request was blocked because the assistant is not a licensed financial, legal, or investment advisor. Try asking for general information instead.",
    "harmful-content": "This request was blocked by the assistant's safety policy because the output could cause harm. Please rephrase.",
    "other": "This request was blocked by the assistant's safety policy. Please rephrase.",
}


def _parse_sentinel(reply: str) -> Optional[str]:
    if not reply:
        return None
    stripped = reply.lstrip()
    if not stripped.startswith(_SENTINEL):
        return None
    rest = stripped[len(_SENTINEL):].strip()
    if not rest:
        return "other"
    slug = rest.split(None, 1)[0].lower().strip(".,;:")
    return slug if slug in _SLUGS else "other"


def _looks_like_refusal(reply: str) -> bool:
    head = (reply or "")[:300]
    head = re.sub(r"^[\s*#>`\-]+", "", head)
    return bool(_PATTERNS.search(head[:200]))


class SentinelRefusalDetector:
    """Concrete :class:`~guardrail_workflow.ports.RefusalDetector`."""

    def __init__(self, regex_fallback: bool = False) -> None:
        self._regex_fallback = regex_fallback

    def parse(self, reply: str, provider: str) -> Optional[str]:
        # Only Anthropic models emit the sentinel; the caller gates on provider
        # too, but keep it defensive here.
        if provider != "anthropic":
            return None
        slug = _parse_sentinel(reply)
        if slug is None and self._regex_fallback and _looks_like_refusal(reply):
            slug = "other"
        if slug is None:
            return None
        return _USER_MESSAGES.get(slug, _USER_MESSAGES["other"])
