"""Additive chat endpoint that runs guardrails + model routing via the
in-process ``guardrail_workflow`` (Runtime A).

Same app concerns as ``/api/chat`` — auth, quota, session/history, persistence,
audit — but the guardrail pipeline (PII redaction, Content Safety in/out, Prompt
Shields, per-model routing, Anthropic-refusal detection) is delegated to the
:class:`~guardrail_workflow.Workflow` built in ``main.py``'s lifespan from
api-py's existing service singletons. The legacy ``/api/chat`` path is untouched.

Scope (see plan): prompt-path only — attachments and the deprecated ``messages[]``
shape are not supported here yet.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request

from auth import UserContext, get_current_user
from schemas import ChatRequest, ChatResponse, GuardrailReport, QuotaReport, QuotaWindow
from services.storage import SessionForbidden, SessionNotFound

from guardrail_workflow import (
    BLOCK_STAGE_RESPONSE_SAFETY,
    ChatTurn,
    GuardrailRequest,
    run_in_process,
)

log = logging.getLogger(__name__)

router = APIRouter(tags=["workflow-chat"])

# Stages that mean "don't persist this turn" — mirrors api-py/main.py, where a
# prompt-safety / content-filter / refusal block returns before persistence, but
# a response-safety block (and success) persists the redacted prompt + reply.
_DROP_TURN_STAGES = {"content_safety:prompt", "foundry:content_filter", "model:refusal"}


def _quota_report(status) -> QuotaReport:
    return QuotaReport(
        daily=QuotaWindow(
            used=status.daily.used,
            cap=status.daily.cap,
            warn=status.daily.warn,
            blocked=status.daily.blocked,
        ),
        monthly=QuotaWindow(
            used=status.monthly.used,
            cap=status.monthly.cap,
            warn=status.monthly.warn,
            blocked=status.monthly.blocked,
        ),
        warning=status.warning,
        blocked=status.blocked,
    )


@router.post("/api/workflow-chat", response_model=ChatResponse)
async def workflow_chat(
    req: ChatRequest,
    request: Request,
    user: UserContext = Depends(get_current_user),
) -> ChatResponse:
    state = request.app.state
    settings = state.settings
    catalog = state.catalog
    sessions = state.stores.sessions
    usage = state.usage
    audit = state.audit
    workflow = getattr(state, "guardrail_workflow", None)

    if not getattr(settings, "workflow_chat_enabled", True) or workflow is None:
        raise HTTPException(status_code=404, detail="Workflow chat is not enabled")

    model = catalog.get(req.model_id)
    if model is None:
        raise HTTPException(status_code=400, detail=f"Unknown model '{req.model_id}'")

    # Scope: prompt-path only.
    if req.uses_legacy_messages:
        raise HTTPException(
            status_code=400,
            detail="messages[] is not supported on /api/workflow-chat; send sessionId + message",
        )
    if req.attachments:
        raise HTTPException(
            status_code=400,
            detail="Attachments are not supported on /api/workflow-chat yet",
        )
    if req.message is None or req.message.role.lower() != "user":
        raise HTTPException(
            status_code=400, detail="'message' must be present and have role 'user'"
        )
    new_user_message = req.message

    # --- Resolve or create the session, load prior history -------------------
    if req.session_id:
        try:
            existing = await sessions.get_session(
                user_id=user.user_id, session_id=req.session_id
            )
        except (SessionNotFound, SessionForbidden):
            raise HTTPException(status_code=404, detail="Session not found")
        session_id = req.session_id
        if existing.turn_count >= settings.session_max_turns:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "session_turn_cap",
                    "message": (
                        f"Session turn cap reached ({settings.session_max_turns}); "
                        "start a new session."
                    ),
                    "cap": settings.session_max_turns,
                },
            )
    else:
        new_session = await sessions.create_session(
            user_id=user.user_id, model_id=model.id
        )
        session_id = new_session.id
        audit.log_session_event(
            action="session.create",
            user=user.user_id,
            object_id=user.object_id,
            session_id=session_id,
        )

    history_rows = await sessions.load_messages(
        user_id=user.user_id,
        session_id=session_id,
        limit_last_turns=settings.session_context_max_turns,
    )
    history = [ChatTurn(role=r.role, content=r.content) for r in history_rows]

    # --- Quota gate ----------------------------------------------------------
    usage_status = await usage.check(user.user_id)
    if usage_status.blocked:
        reason = (
            "Daily token cap reached"
            if usage_status.daily.blocked
            else "Monthly token cap reached"
        )
        _audit_chat(
            audit, model, blocked_by="quota", reason=reason,
            user=user, session_id=session_id, status=usage_status, quota_blocked=True,
        )
        raise HTTPException(
            status_code=429,
            detail={
                "message": reason,
                "quota": _quota_report(usage_status).model_dump(by_alias=True),
            },
        )

    # --- Run the guardrail workflow (redact → safety → route → safety) -------
    guardrail_req = GuardrailRequest(
        model_id=model.id,
        prompt=new_user_message.content,
        history=history,
    )
    try:
        result = await run_in_process(workflow, guardrail_req)
    except Exception as ex:  # noqa: BLE001 — transport/model failure → 502
        log.exception("Guardrail workflow failed for model '%s'", model.id)
        raise HTTPException(status_code=502, detail=f"Model call failed: {ex}") from ex

    # --- Persist (redacted prompt + reply) + record usage --------------------
    drop_turn = result.block_stage in _DROP_TURN_STAGES
    if session_id is not None and not drop_turn:
        await sessions.append_message(
            user_id=user.user_id,
            session_id=session_id,
            role="user",
            content=result.redacted_prompt,
            prompt_tokens_delta=result.prompt_tokens or 0,
        )
        await sessions.append_message(
            user_id=user.user_id,
            session_id=session_id,
            role="assistant",
            content=result.reply,
            completion_tokens_delta=result.completion_tokens or 0,
        )

    await usage.record(
        user.user_id, result.prompt_tokens or 0, result.completion_tokens or 0
    )
    post_status = await usage.check(user.user_id)

    blocked_by = result.block_stage or "none"
    response_blocked = result.block_stage == BLOCK_STAGE_RESPONSE_SAFETY
    prompt_blocked = result.blocked and not response_blocked

    _audit_chat(
        audit, model,
        blocked_by=blocked_by,
        reason=result.block_reason,
        backend=getattr(state.foundry, "backend", None),
        redacted_fields=result.redacted_fields,
        jailbreak=result.jailbreak_detected,
        prompt_tokens=result.prompt_tokens,
        completion_tokens=result.completion_tokens,
        prompt_text=result.redacted_prompt,
        response_text=result.reply,
        user=user, session_id=session_id, status=post_status,
    )

    return ChatResponse(
        reply=result.reply,
        model_id=model.id,
        session_id=session_id,
        guardrails=GuardrailReport(
            prompt_blocked=prompt_blocked,
            response_blocked=response_blocked,
            block_reason=result.block_reason,
            redacted_fields=result.redacted_fields,
            prompt_severities=result.prompt_severities,
            response_severities=result.response_severities,
            jailbreak_detected=result.jailbreak_detected,
            attachments=[],
        ),
        prompt_tokens=result.prompt_tokens,
        completion_tokens=result.completion_tokens,
        quota=_quota_report(post_status),
        session_attachments=None,
    )


def _audit_chat(
    audit,
    model,
    *,
    blocked_by: str,
    reason,
    backend=None,
    redacted_fields=None,
    jailbreak: bool = False,
    prompt_tokens=None,
    completion_tokens=None,
    prompt_text=None,
    response_text=None,
    user: UserContext,
    session_id,
    status=None,
    quota_blocked: bool = False,
) -> None:
    audit.log_chat(
        model_id=model.id,
        deployment_name=model.deployment_name,
        backend=backend,
        blocked_by=blocked_by,
        reason=reason,
        redacted_fields=redacted_fields or [],
        jailbreak_detected=jailbreak,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        prompt_text=prompt_text,
        response_text=response_text,
        user=user.user_id,
        object_id=user.object_id,
        session_id=session_id,
        daily_used=status.daily.used if status else None,
        daily_cap=status.daily.cap if status else None,
        monthly_used=status.monthly.used if status else None,
        monthly_cap=status.monthly.cap if status else None,
        quota_warned=status.warning if status else False,
        quota_blocked=quota_blocked,
    )
