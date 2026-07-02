from __future__ import annotations

from datetime import datetime
from typing import Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.alias_generators import to_camel


class CamelModel(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        protected_namespaces=(),
    )


Role = Literal["system", "user", "assistant"]


class ChatMessage(CamelModel):
    role: str
    content: str


class Attachment(CamelModel):
    name: str
    mime_type: str = "text/plain"
    size_bytes: int
    # Text content already extracted client-side. v1 supports text-only files
    # (.txt/.md/.csv/.json/.log); binary formats (PDF, DOCX) are deferred.
    content: str


class ChatRequest(CamelModel):
    model_id: str
    # New shape: server owns history; client sends one message + sessionId.
    session_id: Optional[str] = None
    message: Optional[ChatMessage] = None
    # Deprecated shape: full messages[] array (kept for one release).
    messages: Optional[List[ChatMessage]] = None
    attachments: List[Attachment] = []

    @model_validator(mode="after")
    def _require_message_or_messages(self) -> "ChatRequest":
        if self.message is None and not self.messages:
            raise ValueError("Either 'message' or 'messages' is required")
        if self.message is not None and self.messages:
            raise ValueError(
                "Send either 'message' (new) or 'messages' (deprecated), not both"
            )
        return self

    @property
    def uses_legacy_messages(self) -> bool:
        return self.messages is not None and self.message is None


class ModelInfo(CamelModel):
    id: str
    display_name: str
    deployment_name: str
    # Service-managed Foundry agent backing this model (control plane).
    agent_name: str
    agent_version: Optional[str] = None
    provider: str = "azure_openai"


class AttachmentReport(CamelModel):
    name: str
    redacted_fields: List[str]
    blocked: bool
    block_reason: Optional[str] = None


class GuardrailReport(CamelModel):
    prompt_blocked: bool
    response_blocked: bool
    block_reason: Optional[str]
    redacted_fields: List[str]
    prompt_severities: Dict[str, int]
    response_severities: Dict[str, int]
    jailbreak_detected: bool
    attachments: List[AttachmentReport] = []


class QuotaWindow(CamelModel):
    used: int
    cap: int
    warn: bool
    blocked: bool


class QuotaReport(CamelModel):
    daily: QuotaWindow
    monthly: QuotaWindow
    warning: bool
    blocked: bool


class ChatResponse(CamelModel):
    reply: str
    model_id: str
    session_id: Optional[str] = None
    guardrails: GuardrailReport
    prompt_tokens: Optional[int]
    completion_tokens: Optional[int]
    quota: Optional[QuotaReport] = None
    # Snapshot of the session-scoped attachment library (after this turn).
    # None in legacy `messages[]` mode where there is no server-side session.
    session_attachments: Optional["SessionAttachmentList"] = None


# --- Sessions ---------------------------------------------------------------


class CreateSessionRequest(CamelModel):
    model_id: str
    title: Optional[str] = Field(default=None, max_length=200)


class PatchSessionRequest(CamelModel):
    title: str = Field(min_length=1, max_length=200)


class SessionInfo(CamelModel):
    id: str
    title: str
    model_id: str
    created_at: datetime
    updated_at: datetime
    turn_count: int
    total_prompt_tokens: int
    total_completion_tokens: int


class SessionDetail(SessionInfo):
    messages: List[ChatMessage] = []
    attachments: Optional["SessionAttachmentList"] = None


class SessionList(CamelModel):
    items: List[SessionInfo]


# --- Session attachments ----------------------------------------------------


class SessionAttachmentInfo(CamelModel):
    id: str
    session_id: str
    name: str
    mime_type: str
    size_bytes: int
    redacted_fields: List[str] = []
    created_at: datetime


class SessionAttachmentList(CamelModel):
    items: List[SessionAttachmentInfo]
    # How many of the listed attachments were actually included in the
    # current/last prompt (newest-first up to the context budget). Anything
    # beyond this index was evicted from the model's view.
    included_count: Optional[int] = None
    evicted_count: int = 0
    total_bytes: int = 0
    budget_bytes: Optional[int] = None


class UploadAttachmentRequest(CamelModel):
    name: str
    mime_type: str = "text/plain"
    size_bytes: int
    # Text content already extracted client-side. v1 supports text-only files;
    # binary formats (PDF, DOCX) are deferred (see plan / docs).
    content: str


class UploadAttachmentResponse(CamelModel):
    attachment: SessionAttachmentInfo
    report: AttachmentReport
    library: SessionAttachmentList
