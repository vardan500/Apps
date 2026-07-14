"""Public I/O contract for the guardrail workflow.

These models are the boundary between a caller (``api-py`` in-process, or the
hosted Foundry agent's ``invocations`` endpoint) and the workflow. Keep them
transport-agnostic — snake_case fields; the hosted runtime can serialize with
aliases if a camelCase wire format is needed later.
"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, ConfigDict, Field

# --- Block-stage taxonomy ----------------------------------------------------
# Mirrors the ``blocked_by`` values recorded by api-py's audit layer
# (``api-py/audit.py`` / ``main.py``) so the two paths stay queryable the same
# way in KQL.
BLOCK_STAGE_PROMPT_SAFETY = "content_safety:prompt"
BLOCK_STAGE_CONTENT_FILTER = "foundry:content_filter"
BLOCK_STAGE_REFUSAL = "model:refusal"
BLOCK_STAGE_RESPONSE_SAFETY = "content_safety:response"


class ChatTurn(BaseModel):
    """One conversation turn passed to the model router."""

    role: str
    content: str


class GuardrailRequest(BaseModel):
    """Workflow input: which model to use and the prompt to guard.

    ``history`` is optional prior context (already redacted at persistence time
    by the caller); only ``prompt`` is redacted inside the workflow.
    """

    # ``model_id`` would otherwise trip pydantic's protected ``model_`` namespace.
    model_config = ConfigDict(protected_namespaces=())

    model_id: str
    prompt: str
    history: list[ChatTurn] = Field(default_factory=list)


class ModelReply(BaseModel):
    """What a :class:`~guardrail_workflow.ports.ModelRouter` returns."""

    text: str
    # Model family, gates Anthropic refusal detection ("anthropic" vs "azure_openai").
    provider: str = "azure_openai"
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None


class GuardrailResult(BaseModel):
    """Workflow output: the guarded reply plus a structured guardrail report."""

    reply: str
    # The redacted prompt actually sent to the model — callers persist THIS (not
    # the raw input) so masked PII doesn't leak back into later turns.
    redacted_prompt: str = ""
    blocked: bool = False
    block_stage: Optional[str] = None
    block_reason: Optional[str] = None
    redacted_fields: list[str] = Field(default_factory=list)
    prompt_severities: dict[str, int] = Field(default_factory=dict)
    response_severities: dict[str, int] = Field(default_factory=dict)
    jailbreak_detected: bool = False
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
