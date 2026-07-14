"""Concrete ``Redactor`` for the hosted runtime — DEFERRED (stub).

The redaction logic lives in api-py today (``services/language_pii.py`` +
``services/pii_redactor.py``). The hosted container can't import api-py, so
Runtime B needs its own copy. Per the plan, we DON'T duplicate it now: when
Runtime B actually ships, extract those two modules into a shared library that
both ``api-py/services/`` and this package import, then implement
``build_redactor`` to return that ``PiiScrubber`` built from ``cfg``.

Until then this raises so a premature deploy fails loudly with guidance.
"""

from __future__ import annotations

from guardrail_workflow import Redactor

from .config import HostedConfig


def build_redactor(cfg: HostedConfig) -> Redactor:
    raise NotImplementedError(
        "Hosted redactor not wired yet. Extract api-py's PiiScrubber + PiiRedactor "
        "(services/language_pii.py, services/pii_redactor.py) into a shared library "
        "and construct it here from cfg. See the package README 'Code-sharing note'."
    )
