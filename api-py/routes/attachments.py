"""Session-scoped attachment endpoints.

Lifecycle for an uploaded file:

  1. Validate (extension, per-file size, per-session count + total-bytes caps).
  2. Run the same guardrail pipeline as `/api/chat`:
       PiiRedactor -> PiiScrubber -> ContentSafetyGuard.inspect_document.
     If Content Safety blocks, the row is never persisted and the API returns
     422 with a structured `AttachmentReport` so the UI can surface why.
  3. Persist the *redacted* bytes to Blob (via the API's own identity — end
     users never get direct Blob access) and the metadata to SQL.
  4. Audit a `attachment.create` event.

Listing / deletion are owner-scoped: cross-user access returns 404 (we never
leak existence).
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from audit import AuditLogger
from auth import UserContext, get_current_user
from schemas import (
    AttachmentReport,
    SessionAttachmentInfo,
    SessionAttachmentList,
    UploadAttachmentRequest,
    UploadAttachmentResponse,
)
from services.content_safety import ContentSafetyGuard
from services.language_pii import PiiScrubber
from services.storage import (
    AttachmentLimitExceeded,
    AttachmentNotFound,
    AttachmentRow,
    SessionForbidden,
    SessionNotFound,
)


log = logging.getLogger("tcai.attachments")

router = APIRouter(prefix="/api/sessions/{session_id}/attachments", tags=["attachments"])


def _attachment_extension(name: str) -> str:
    idx = name.rfind(".")
    return name[idx:].lower() if idx >= 0 else ""


def _to_info(row: AttachmentRow) -> SessionAttachmentInfo:
    return SessionAttachmentInfo(
        id=row.id,
        session_id=row.session_id,
        name=row.name,
        mime_type=row.mime_type,
        size_bytes=row.size_bytes,
        redacted_fields=list(row.redacted_fields),
        created_at=row.created_at,
    )


def _library_snapshot(
    rows: list[AttachmentRow],
    *,
    budget_bytes: int,
    included_count: Optional[int] = None,
    evicted_count: int = 0,
) -> SessionAttachmentList:
    return SessionAttachmentList(
        items=[_to_info(r) for r in rows],
        included_count=included_count,
        evicted_count=evicted_count,
        total_bytes=sum(r.size_bytes for r in rows),
        budget_bytes=budget_bytes if budget_bytes > 0 else None,
    )


@router.get("", response_model=SessionAttachmentList)
async def list_attachments(
    session_id: str,
    request: Request,
    user: UserContext = Depends(get_current_user),
) -> SessionAttachmentList:
    settings = request.app.state.settings
    store = request.app.state.stores.attachments
    try:
        rows = await store.list(user_id=user.user_id, session_id=session_id)
    except (SessionNotFound, SessionForbidden):
        raise HTTPException(status_code=404, detail="Session not found")
    return _library_snapshot(
        rows, budget_bytes=settings.session_attachment_context_budget_bytes
    )


@router.post("", response_model=UploadAttachmentResponse, status_code=201)
async def upload_attachment(
    session_id: str,
    body: UploadAttachmentRequest,
    request: Request,
    user: UserContext = Depends(get_current_user),
) -> UploadAttachmentResponse:
    settings = request.app.state.settings
    store = request.app.state.stores.attachments
    redactor: PiiScrubber = request.app.state.redactor
    guard: ContentSafetyGuard = request.app.state.guard
    audit: AuditLogger = request.app.state.audit

    # --- Cheap upfront validation --------------------------------------------
    ext = _attachment_extension(body.name)
    allowed = {e.lower() for e in settings.allowed_attachment_extensions}
    if ext not in allowed:
        raise HTTPException(
            status_code=400,
            detail=f"Attachment '{body.name}': extension '{ext}' not allowed",
        )
    raw_bytes = body.content.encode("utf-8")
    if len(raw_bytes) > settings.max_attachment_bytes:
        raise HTTPException(
            status_code=400,
            detail=f"Attachment '{body.name}' exceeds per-file limit",
        )
    # Ownership check before we pay for the guardrail roundtrips.
    try:
        await request.app.state.stores.sessions.get_session(
            user_id=user.user_id, session_id=session_id
        )
    except (SessionNotFound, SessionForbidden):
        raise HTTPException(status_code=404, detail="Session not found")

    # --- Guardrail pipeline: redaction first, then Content Safety -----------
    clean_text, hits = await redactor.redact(body.content)
    verdict = await guard.inspect_document(clean_text)
    report = AttachmentReport(
        name=body.name, redacted_fields=list(hits), blocked=verdict.blocked
    )
    if verdict.blocked:
        report.block_reason = verdict.reason
        # Refresh the library snapshot so the UI doesn't drop unrelated state.
        existing = await store.list(user_id=user.user_id, session_id=session_id)
        library = _library_snapshot(
            existing,
            budget_bytes=settings.session_attachment_context_budget_bytes,
        )
        log.info(
            "Attachment upload blocked by Content Safety: session=%s name=%s reason=%s",
            session_id,
            body.name,
            verdict.reason,
        )
        raise HTTPException(
            status_code=422,
            detail={
                "code": "attachment_blocked",
                "message": (
                    f"Attachment '{body.name}' was blocked by content safety "
                    f"policy: {verdict.reason}"
                ),
                "report": report.model_dump(by_alias=True),
                "library": library.model_dump(by_alias=True),
            },
        )

    # --- Persist redacted bytes ---------------------------------------------
    clean_bytes = clean_text.encode("utf-8")
    try:
        row = await store.create(
            user_id=user.user_id,
            session_id=session_id,
            name=body.name,
            mime_type=body.mime_type,
            content=clean_bytes,
            redacted_fields=list(hits),
            max_count=settings.session_attachment_max_count,
            total_bytes_cap=settings.session_attachment_total_bytes_cap,
        )
    except (SessionNotFound, SessionForbidden):
        raise HTTPException(status_code=404, detail="Session not found")
    except AttachmentLimitExceeded as ex:
        raise HTTPException(
            status_code=409,
            detail={
                "code": f"attachment_limit:{ex.reason}",
                "message": str(ex),
            },
        )

    audit.log_session_event(
        action="attachment.create",
        user=user.user_id, object_id=user.object_id,
        session_id=session_id,
        attachment_id=row.id,
        attachment_name=row.name,
        attachment_bytes=row.size_bytes,
    )

    rows = await store.list(user_id=user.user_id, session_id=session_id)
    return UploadAttachmentResponse(
        attachment=_to_info(row),
        report=report,
        library=_library_snapshot(
            rows, budget_bytes=settings.session_attachment_context_budget_bytes
        ),
    )


@router.delete("/{attachment_id}", status_code=204, response_class=Response)
async def delete_attachment(
    session_id: str,
    attachment_id: str,
    request: Request,
    user: UserContext = Depends(get_current_user),
) -> Response:
    store = request.app.state.stores.attachments
    audit: AuditLogger = request.app.state.audit
    try:
        # Capture name+size for the audit event before soft-delete.
        existing = await store.get(
            user_id=user.user_id,
            session_id=session_id,
            attachment_id=attachment_id,
        )
        await store.delete(
            user_id=user.user_id,
            session_id=session_id,
            attachment_id=attachment_id,
        )
    except (SessionNotFound, SessionForbidden, AttachmentNotFound):
        raise HTTPException(status_code=404, detail="Attachment not found")

    audit.log_session_event(
        action="attachment.delete",
        user=user.user_id, object_id=user.object_id,
        session_id=session_id,
        attachment_id=existing.id,
        attachment_name=existing.name,
        attachment_bytes=existing.size_bytes,
    )
    return Response(status_code=204)
