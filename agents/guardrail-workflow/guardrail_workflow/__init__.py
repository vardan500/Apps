"""Guardrail workflow — a Microsoft Agent Framework workflow that runs the
AIConcierge guardrail pipeline (PII redaction → Content Safety + Prompt Shields
→ per-model Foundry routing → response Content Safety + Anthropic-refusal
detection) and returns a structured guardrail report.

Standalone: depends only on the service Protocols in :mod:`guardrail_workflow.ports`,
never on ``api-py``. Runs in-process (api-py injects its live singletons) or as a
hosted Foundry agent (see ``hosted/``).
"""

from __future__ import annotations

from .contract import (
    BLOCK_STAGE_CONTENT_FILTER,
    BLOCK_STAGE_PROMPT_SAFETY,
    BLOCK_STAGE_REFUSAL,
    BLOCK_STAGE_RESPONSE_SAFETY,
    ChatTurn,
    GuardrailRequest,
    GuardrailResult,
    ModelReply,
)
from .errors import ContentFilterBlocked
from .ports import ModelRouter, RefusalDetector, Redactor, SafetyGuard, SafetyVerdict
from .refusal import SentinelRefusalDetector
from .workflow import build_guardrail_workflow, run_in_process

__all__ = [
    "BLOCK_STAGE_CONTENT_FILTER",
    "BLOCK_STAGE_PROMPT_SAFETY",
    "BLOCK_STAGE_REFUSAL",
    "BLOCK_STAGE_RESPONSE_SAFETY",
    "ChatTurn",
    "ContentFilterBlocked",
    "GuardrailRequest",
    "GuardrailResult",
    "ModelReply",
    "ModelRouter",
    "Redactor",
    "RefusalDetector",
    "SafetyGuard",
    "SafetyVerdict",
    "SentinelRefusalDetector",
    "build_guardrail_workflow",
    "run_in_process",
]
