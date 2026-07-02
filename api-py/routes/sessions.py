"""Session CRUD endpoints.

All endpoints are scoped to the current user (resolved by ``get_current_user``);
the store enforces ownership at the row level so a leaked id can't reveal
another user's history.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from auth import UserContext, get_current_user
from audit import AuditLogger
from schemas import (
    ChatMessage,
    CreateSessionRequest,
    PatchSessionRequest,
    SessionAttachmentInfo,
    SessionAttachmentList,
    SessionDetail,
    SessionInfo,
    SessionList,
)
from services.storage import (
    SessionForbidden,
    SessionNotFound,
    SessionStore,
)


router = APIRouter(prefix="/api/sessions", tags=["sessions"])


def _to_info(row) -> SessionInfo:
    return SessionInfo(
        id=row.id,
        title=row.title,
        model_id=row.model_id,
        created_at=row.created_at,
        updated_at=row.updated_at,
        turn_count=row.turn_count,
        total_prompt_tokens=row.total_prompt_tokens,
        total_completion_tokens=row.total_completion_tokens,
    )


def _store(request: Request) -> SessionStore:
    return request.app.state.stores.sessions


def _audit(request: Request) -> AuditLogger:
    return request.app.state.audit


@router.post("", response_model=SessionInfo, status_code=201)
async def create_session(
    body: CreateSessionRequest,
    request: Request,
    user: UserContext = Depends(get_current_user),
) -> SessionInfo:
    catalog = request.app.state.catalog
    if catalog.get(body.model_id) is None:
        raise HTTPException(status_code=400, detail=f"Unknown model '{body.model_id}'")
    row = await _store(request).create_session(
        user_id=user.user_id, model_id=body.model_id, title=body.title
    )
    _audit(request).log_session_event(
        action="session.create", user=user.user_id, object_id=user.object_id, session_id=row.id
    )
    return _to_info(row)


@router.get("", response_model=SessionList)
async def list_sessions(
    request: Request,
    limit: int = 50,
    offset: int = 0,
    user: UserContext = Depends(get_current_user),
) -> SessionList:
    rows = await _store(request).list_sessions(
        user_id=user.user_id, limit=min(max(limit, 1), 200), offset=max(offset, 0)
    )
    return SessionList(items=[_to_info(r) for r in rows])


@router.get("/{session_id}", response_model=SessionDetail)
async def get_session(
    session_id: str,
    request: Request,
    user: UserContext = Depends(get_current_user),
) -> SessionDetail:
    store = _store(request)
    try:
        row = await store.get_session(user_id=user.user_id, session_id=session_id)
        messages = await store.load_messages(
            user_id=user.user_id, session_id=session_id
        )
        attachment_rows = await request.app.state.stores.attachments.list(
            user_id=user.user_id, session_id=session_id
        )
    except SessionNotFound:
        raise HTTPException(status_code=404, detail="Session not found")
    except SessionForbidden:
        raise HTTPException(status_code=404, detail="Session not found")

    settings = request.app.state.settings
    budget = settings.session_attachment_context_budget_bytes
    attachments = SessionAttachmentList(
        items=[
            SessionAttachmentInfo(
                id=a.id,
                session_id=a.session_id,
                name=a.name,
                mime_type=a.mime_type,
                size_bytes=a.size_bytes,
                redacted_fields=list(a.redacted_fields),
                created_at=a.created_at,
            )
            for a in attachment_rows
        ],
        total_bytes=sum(a.size_bytes for a in attachment_rows),
        budget_bytes=budget if budget > 0 else None,
    )

    base = _to_info(row).model_dump(by_alias=False)
    return SessionDetail(
        **base,
        messages=[ChatMessage(role=m.role, content=m.content) for m in messages],
        attachments=attachments,
    )


@router.patch("/{session_id}", response_model=SessionInfo)
async def patch_session(
    session_id: str,
    body: PatchSessionRequest,
    request: Request,
    user: UserContext = Depends(get_current_user),
) -> SessionInfo:
    try:
        row = await _store(request).rename_session(
            user_id=user.user_id, session_id=session_id, title=body.title
        )
    except (SessionNotFound, SessionForbidden):
        raise HTTPException(status_code=404, detail="Session not found")
    _audit(request).log_session_event(
        action="session.rename", user=user.user_id, object_id=user.object_id, session_id=session_id
    )
    return _to_info(row)


@router.delete("/{session_id}", status_code=204, response_class=Response)
async def delete_session(
    session_id: str,
    request: Request,
    user: UserContext = Depends(get_current_user),
) -> Response:
    try:
        await _store(request).soft_delete_session(
            user_id=user.user_id, session_id=session_id
        )
    except (SessionNotFound, SessionForbidden):
        raise HTTPException(status_code=404, detail="Session not found")
    _audit(request).log_session_event(
        action="session.delete", user=user.user_id, object_id=user.object_id, session_id=session_id
    )
    return Response(status_code=204)
