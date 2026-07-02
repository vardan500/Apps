"""SQL + Blob backed implementation of :class:`AttachmentStore`.

Caller contract (the routes layer owns the guardrail pipeline):

* ``content`` is the **already-redacted** UTF-8 text bytes — the bytes that
  will be written to Blob and re-injected on subsequent turns. The store
  never sees the raw upload.
* ``redacted_fields`` is the list of redaction tags produced upstream. We
  persist it as JSON so the chat loop and audit pipeline can surface it on
  every reuse.

Cap enforcement (count + total-bytes) happens inside the same transaction
that inserts the new row, so two concurrent uploads can't both squeeze past
the limit.

Blob access uses the API's own identity (managed identity in prod, conn
string in local dev). End users never touch Blob directly — uploads and
downloads always proxy through this layer so the per-session ownership
check and the guardrail pipeline always run.
"""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models import Session as SessionModel, SessionAttachment
from . import (
    AttachmentLimitExceeded,
    AttachmentNotFound,
    AttachmentRow,
    SessionForbidden,
    SessionNotFound,
)
from .blob_client import AttachmentBlobClient


log = logging.getLogger("tcai.attachments.store")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _new_attachment_id() -> str:
    """Time-sortable id: base36 ms timestamp + 8 random hex chars.

    Mirrors :func:`sql_store._new_session_id` so attachment ids sort in
    creation order — handy when scanning a session's library.
    """
    ts = int(_now().timestamp() * 1000)
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyz"
    ts36 = ""
    n = ts
    while n:
        n, r = divmod(n, 36)
        ts36 = alphabet[r] + ts36
    return ts36 + secrets.token_hex(4)


def _to_row(a: SessionAttachment) -> AttachmentRow:
    try:
        fields = json.loads(a.redacted_fields) if a.redacted_fields else []
        if not isinstance(fields, list):
            fields = []
    except json.JSONDecodeError:
        fields = []
    return AttachmentRow(
        id=a.id,
        session_id=a.session_id,
        user_id=a.user_id,
        name=a.name,
        mime_type=a.mime_type,
        size_bytes=a.size_bytes,
        sha256=a.sha256,
        blob_container=a.blob_container,
        blob_key=a.blob_key,
        redacted_fields=fields,
        created_at=a.created_at,
        deleted_at=a.deleted_at,
    )


def _blob_key(session_id: str, attachment_id: str) -> str:
    return f"sessions/{session_id}/{attachment_id}"


class SqlAttachmentStore:
    """Persistent session-scoped attachment store.

    Layout: one row per attachment in ``session_attachments``; redacted bytes
    in Blob at ``sessions/{session_id}/{attachment_id}``. Soft-delete on the
    row (retention), hard-delete on the blob (limit data-at-rest exposure).
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        blob: AttachmentBlobClient,
    ) -> None:
        self._sf = session_factory
        self._blob = blob

    # --- internal helpers --------------------------------------------------

    async def _load_owned_session(
        self, db: AsyncSession, *, user_id: str, session_id: str
    ) -> SessionModel:
        row = await db.get(SessionModel, session_id)
        if row is None or row.deleted_at is not None:
            raise SessionNotFound(session_id)
        if row.user_id != user_id:
            raise SessionForbidden(session_id)
        return row

    async def _load_owned_attachment(
        self,
        db: AsyncSession,
        *,
        user_id: str,
        session_id: str,
        attachment_id: str,
        include_deleted: bool = False,
    ) -> SessionAttachment:
        await self._load_owned_session(db, user_id=user_id, session_id=session_id)
        row = await db.get(SessionAttachment, attachment_id)
        if row is None or row.session_id != session_id:
            raise AttachmentNotFound(attachment_id)
        if not include_deleted and row.deleted_at is not None:
            raise AttachmentNotFound(attachment_id)
        return row

    # --- protocol ----------------------------------------------------------

    async def create(
        self,
        *,
        user_id: str,
        session_id: str,
        name: str,
        mime_type: str,
        content: bytes,
        redacted_fields: list[str],
        max_count: int,
        total_bytes_cap: int,
    ) -> AttachmentRow:
        size = len(content)
        attachment_id = _new_attachment_id()
        key = _blob_key(session_id, attachment_id)
        digest = hashlib.sha256(content).hexdigest()
        now = _now()

        # Phase 1: cap check + DB insert in a single transaction so two
        # concurrent uploads can't both slip past the limit. We do NOT
        # touch Blob inside the transaction — blob upload happens after
        # the row is reserved, then we flip the transaction commit on
        # success / roll back + delete the blob on failure.
        async with self._sf() as db, db.begin():
            await self._load_owned_session(
                db, user_id=user_id, session_id=session_id
            )

            count_res = await db.execute(
                select(func.count(SessionAttachment.id)).where(
                    SessionAttachment.session_id == session_id,
                    SessionAttachment.deleted_at.is_(None),
                )
            )
            current_count = count_res.scalar() or 0
            if max_count > 0 and current_count >= max_count:
                raise AttachmentLimitExceeded(
                    f"Session already has {current_count} attachments "
                    f"(max {max_count}).",
                    reason="count",
                )

            bytes_res = await db.execute(
                select(func.coalesce(func.sum(SessionAttachment.size_bytes), 0)).where(
                    SessionAttachment.session_id == session_id,
                    SessionAttachment.deleted_at.is_(None),
                )
            )
            current_bytes = int(bytes_res.scalar() or 0)
            if total_bytes_cap > 0 and current_bytes + size > total_bytes_cap:
                raise AttachmentLimitExceeded(
                    f"Adding '{name}' ({size} B) would exceed the per-session "
                    f"storage cap ({total_bytes_cap} B).",
                    reason="bytes",
                )

            row = SessionAttachment(
                id=attachment_id,
                session_id=session_id,
                user_id=user_id,
                name=name,
                mime_type=mime_type or "text/plain",
                size_bytes=size,
                sha256=digest,
                blob_container=self._blob.container,
                blob_key=key,
                redacted_fields=json.dumps(list(redacted_fields)),
                created_at=now,
            )
            db.add(row)
            # `db.begin()` commits on context exit.

        # Phase 2: upload the blob. If this fails we must undo the row so
        # the DB doesn't claim a blob that doesn't exist.
        try:
            await self._blob.upload(
                key, content, content_type=mime_type or "text/plain"
            )
        except Exception:
            log.exception(
                "Blob upload failed for attachment %s; rolling back DB row.",
                attachment_id,
            )
            try:
                async with self._sf() as db, db.begin():
                    persisted = await db.get(SessionAttachment, attachment_id)
                    if persisted is not None:
                        await db.delete(persisted)
            except Exception:  # noqa: BLE001
                log.exception(
                    "Best-effort row rollback failed for attachment %s.",
                    attachment_id,
                )
            raise

        return _to_row(row)

    async def list(
        self, *, user_id: str, session_id: str
    ) -> list[AttachmentRow]:
        async with self._sf() as db:
            await self._load_owned_session(
                db, user_id=user_id, session_id=session_id
            )
            res = await db.execute(
                select(SessionAttachment)
                .where(
                    SessionAttachment.session_id == session_id,
                    SessionAttachment.deleted_at.is_(None),
                )
                .order_by(SessionAttachment.created_at.desc())
            )
            return [_to_row(a) for a in res.scalars().all()]

    async def get(
        self, *, user_id: str, session_id: str, attachment_id: str
    ) -> AttachmentRow:
        async with self._sf() as db:
            row = await self._load_owned_attachment(
                db,
                user_id=user_id,
                session_id=session_id,
                attachment_id=attachment_id,
            )
            return _to_row(row)

    async def delete(
        self, *, user_id: str, session_id: str, attachment_id: str
    ) -> None:
        # Soft-delete the row first; if blob delete fails we still want the
        # row marked deleted so the API stops listing/serving it.
        async with self._sf() as db, db.begin():
            row = await self._load_owned_attachment(
                db,
                user_id=user_id,
                session_id=session_id,
                attachment_id=attachment_id,
            )
            row.deleted_at = _now()
            key = row.blob_key

        try:
            await self._blob.delete(key)
        except Exception:  # noqa: BLE001
            # Logged inside the blob client; surface here as well for context.
            log.warning(
                "Blob hard-delete failed for attachment %s (key=%s); row is "
                "still soft-deleted.",
                attachment_id,
                key,
            )

    async def load_content(self, row: AttachmentRow) -> str:
        data = await self._blob.download(row.blob_key)
        return data.decode("utf-8", errors="replace")
