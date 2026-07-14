"""Concrete ``SafetyGuard`` for the hosted runtime — DEFERRED (stub).

The Content Safety + Prompt Shields logic lives in api-py today
(``services/content_safety.py``). Same story as the redactor: when Runtime B
ships, extract that module into a shared library and implement
``build_safety_guard`` to return that ``ContentSafetyGuard`` built from ``cfg``.

Until then this raises so a premature deploy fails loudly with guidance.
"""

from __future__ import annotations

from guardrail_workflow import SafetyGuard

from .config import HostedConfig


def build_safety_guard(cfg: HostedConfig) -> SafetyGuard:
    raise NotImplementedError(
        "Hosted safety guard not wired yet. Extract api-py's ContentSafetyGuard "
        "(services/content_safety.py) into a shared library and construct it here "
        "from cfg. See the package README 'Code-sharing note'."
    )
