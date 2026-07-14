"""Workflow executors — one per guardrail stage.

Each executor is a thin wrapper over an injected port so behavior stays
identical to api-py's inline pipeline. They pass a mutable
:class:`_PipelineState` down a linear chain; a block sets ``state.blocked`` and
downstream stages no-op, so short-circuiting needs no conditional edges. The
terminal :class:`OutputSafetyExecutor` yields the final
:class:`~guardrail_workflow.contract.GuardrailResult`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from agent_framework import Executor, WorkflowContext, handler
from typing_extensions import Never

from .contract import (
    BLOCK_STAGE_CONTENT_FILTER,
    BLOCK_STAGE_PROMPT_SAFETY,
    BLOCK_STAGE_REFUSAL,
    BLOCK_STAGE_RESPONSE_SAFETY,
    ChatTurn,
    GuardrailRequest,
    GuardrailResult,
)
from .errors import ContentFilterBlocked
from .messages import PROMPT_SAFETY_BLOCK_REPLY, RESPONSE_SAFETY_BLOCK_REPLY
from .ports import ModelRouter, RefusalDetector, SafetyGuard, Redactor


@dataclass
class _PipelineState:
    """Accumulating state threaded through the executor chain."""

    request: GuardrailRequest
    redacted_prompt: str = ""
    redacted_fields: list[str] = field(default_factory=list)
    blocked: bool = False
    block_stage: Optional[str] = None
    block_reason: Optional[str] = None
    reply: str = ""
    prompt_severities: dict[str, int] = field(default_factory=dict)
    response_severities: dict[str, int] = field(default_factory=dict)
    jailbreak_detected: bool = False
    provider: str = "azure_openai"
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None


class RedactExecutor(Executor):
    """Stage 1 — PII redaction (fail-closed). Never blocks."""

    def __init__(self, redactor: Redactor, id: str = "redact") -> None:
        super().__init__(id=id)
        self._redactor = redactor

    @handler
    async def run(
        self, req: GuardrailRequest, ctx: WorkflowContext[_PipelineState]
    ) -> None:
        clean, hits = await self._redactor.redact(req.prompt)
        await ctx.send_message(
            _PipelineState(
                request=req,
                redacted_prompt=clean,
                redacted_fields=list(hits),
            )
        )


class InputSafetyExecutor(Executor):
    """Stage 2 — Content Safety + Prompt Shields on the (redacted) prompt."""

    def __init__(self, guard: SafetyGuard, id: str = "input_safety") -> None:
        super().__init__(id=id)
        self._guard = guard

    @handler
    async def run(
        self, state: _PipelineState, ctx: WorkflowContext[_PipelineState]
    ) -> None:
        verdict = await self._guard.inspect_prompt(state.redacted_prompt)
        state.prompt_severities = dict(getattr(verdict, "severities", {}) or {})
        state.jailbreak_detected = bool(getattr(verdict, "jailbreak_detected", False))
        if verdict.blocked:
            state.blocked = True
            state.block_stage = BLOCK_STAGE_PROMPT_SAFETY
            state.block_reason = verdict.reason
            state.reply = PROMPT_SAFETY_BLOCK_REPLY
        await ctx.send_message(state)


class ModelRouterExecutor(Executor):
    """Stage 3 — route to the per-model Foundry agent and complete."""

    def __init__(self, router: ModelRouter, id: str = "model") -> None:
        super().__init__(id=id)
        self._router = router

    @handler
    async def run(
        self, state: _PipelineState, ctx: WorkflowContext[_PipelineState]
    ) -> None:
        if state.blocked:
            await ctx.send_message(state)
            return

        turns = [ChatTurn(role=t.role, content=t.content) for t in state.request.history]
        turns.append(ChatTurn(role="user", content=state.redacted_prompt))

        try:
            reply = await self._router.complete(state.request.model_id, turns)
        except ContentFilterBlocked as cf:
            state.blocked = True
            state.block_stage = BLOCK_STAGE_CONTENT_FILTER
            state.block_reason = cf.summary
            state.reply = cf.user_message
            await ctx.send_message(state)
            return

        state.reply = reply.text
        state.provider = reply.provider
        state.prompt_tokens = reply.prompt_tokens
        state.completion_tokens = reply.completion_tokens
        await ctx.send_message(state)


class OutputSafetyExecutor(Executor):
    """Stage 4 — Anthropic-refusal detection + Content Safety on the reply.

    Terminal executor: emits the :class:`GuardrailResult`.
    """

    def __init__(
        self,
        guard: SafetyGuard,
        refusal: RefusalDetector,
        id: str = "output_safety",
    ) -> None:
        super().__init__(id=id)
        self._guard = guard
        self._refusal = refusal

    @handler
    async def run(
        self, state: _PipelineState, ctx: WorkflowContext[Never, GuardrailResult]
    ) -> None:
        if not state.blocked and state.reply:
            # Anthropic refuses via a normal 200 — detect the sentinel first.
            refusal_msg = self._refusal.parse(state.reply, state.provider)
            if refusal_msg is not None:
                state.blocked = True
                state.block_stage = BLOCK_STAGE_REFUSAL
                state.block_reason = "Model refused via safety policy"
                state.reply = refusal_msg

        if not state.blocked and state.reply:
            verdict = await self._guard.inspect_response(state.reply)
            state.response_severities = dict(getattr(verdict, "severities", {}) or {})
            if verdict.blocked:
                state.blocked = True
                state.block_stage = BLOCK_STAGE_RESPONSE_SAFETY
                state.block_reason = verdict.reason
                state.reply = RESPONSE_SAFETY_BLOCK_REPLY

        await ctx.yield_output(
            GuardrailResult(
                reply=state.reply,
                redacted_prompt=state.redacted_prompt,
                blocked=state.blocked,
                block_stage=state.block_stage,
                block_reason=state.block_reason,
                redacted_fields=state.redacted_fields,
                prompt_severities=state.prompt_severities,
                response_severities=state.response_severities,
                jailbreak_detected=state.jailbreak_detected,
                prompt_tokens=state.prompt_tokens,
                completion_tokens=state.completion_tokens,
            )
        )
