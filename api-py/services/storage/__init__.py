"""Storage interfaces.

Application code talks to these protocols, not concrete implementations.
Today the only implementation is :mod:`app.services.storage.sql_store`
(SQLite for dev, the same code works against Postgres for prod).

Adding a different backend later is a new module that implements the
same protocols plus a factory entry in :func:`build_stores` — no call-site
changes anywhere else.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional, Protocol


# --- Domain types -----------------------------------------------------------


@dataclass
class SessionRow:
    id: str
    user_id: str
    title: str
    model_id: str
    created_at: datetime
    updated_at: datetime
    turn_count: int
    total_prompt_tokens: int
    total_completion_tokens: int
    deleted_at: Optional[datetime] = None


@dataclass
class MessageRow:
    session_id: str
    turn_index: int
    role: str
    content: str
    created_at: datetime


@dataclass
class AttachmentRow:
    id: str
    session_id: str
    user_id: str
    name: str
    mime_type: str
    size_bytes: int
    sha256: str
    blob_container: str
    blob_key: str
    redacted_fields: list[str]
    created_at: datetime
    deleted_at: Optional[datetime] = None


@dataclass
class QuotaWindowStatus:
    used: int
    cap: int
    warn: bool
    blocked: bool


@dataclass
class UsageStatus:
    daily: QuotaWindowStatus
    monthly: QuotaWindowStatus

    @property
    def blocked(self) -> bool:
        return self.daily.blocked or self.monthly.blocked

    @property
    def warning(self) -> bool:
        return self.daily.warn or self.monthly.warn


# --- Errors -----------------------------------------------------------------


class StorageError(Exception):
    """Base for storage-layer errors that the API layer should translate."""


class SessionNotFound(StorageError):
    pass


class SessionForbidden(StorageError):
    """A session exists but does not belong to this user."""


class AttachmentNotFound(StorageError):
    pass


class AttachmentLimitExceeded(StorageError):
    """Session has hit the configured count or size cap."""

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


# --- Protocols --------------------------------------------------------------


class SessionStore(Protocol):
    async def create_session(
        self, *, user_id: str, model_id: str, title: Optional[str] = None
    ) -> SessionRow: ...

    async def get_session(self, *, user_id: str, session_id: str) -> SessionRow: ...

    async def list_sessions(
        self, *, user_id: str, limit: int = 50, offset: int = 0
    ) -> list[SessionRow]: ...

    async def rename_session(
        self, *, user_id: str, session_id: str, title: str
    ) -> SessionRow: ...

    async def soft_delete_session(self, *, user_id: str, session_id: str) -> None: ...

    async def load_messages(
        self, *, user_id: str, session_id: str, limit_last_turns: Optional[int] = None
    ) -> list[MessageRow]: ...

    async def append_message(
        self,
        *,
        user_id: str,
        session_id: str,
        role: str,
        content: str,
        prompt_tokens_delta: int = 0,
        completion_tokens_delta: int = 0,
    ) -> MessageRow: ...


class UsageStore(Protocol):
    async def get_status(
        self,
        *,
        user_id: str,
        daily_cap: int,
        monthly_cap: int,
        warn_threshold: float,
    ) -> UsageStatus: ...

    async def record(
        self,
        *,
        user_id: str,
        prompt_tokens: int,
        completion_tokens: int,
    ) -> None: ...


class AttachmentStore(Protocol):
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
    ) -> AttachmentRow: ...

    async def list(
        self, *, user_id: str, session_id: str
    ) -> list[AttachmentRow]: ...

    async def get(
        self, *, user_id: str, session_id: str, attachment_id: str
    ) -> AttachmentRow: ...

    async def delete(
        self, *, user_id: str, session_id: str, attachment_id: str
    ) -> None: ...

    async def load_content(self, row: AttachmentRow) -> str: ...


# --- Factory ----------------------------------------------------------------


@dataclass
class Stores:
    sessions: SessionStore
    usage: UsageStore
    attachments: "AttachmentStore"
    aclose_callbacks: list = field(default_factory=list)

    async def aclose(self) -> None:
        for cb in self.aclose_callbacks:
            await cb()


def build_stores(settings, session_factory, *, credential=None) -> Stores:
    """Construct the concrete stores for the configured backend.

    Dispatch is based on the SQLAlchemy URL scheme. SQLite and Postgres
    both go through ``sql_store`` (same code, dialect-aware upsert). When
    a non-SQL backend is added (e.g., Cosmos DB), branch here.
    """
    url = settings.database_url.lower()
    if url.startswith("sqlite") or url.startswith("postgres"):
        from .attachment_store import SqlAttachmentStore
        from .blob_client import build_attachment_blob_client
        from .sql_store import SqlSessionStore, SqlUsageStore

        blob = build_attachment_blob_client(settings, credential)
        return Stores(
            sessions=SqlSessionStore(session_factory),
            usage=SqlUsageStore(session_factory),
            attachments=SqlAttachmentStore(session_factory, blob),
            aclose_callbacks=[blob.aclose],
        )

    raise RuntimeError(f"build_stores: unsupported DATABASE_URL scheme: {url}")
