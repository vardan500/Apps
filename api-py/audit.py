"""Structured audit logging for the chat API.

One ``AuditEvent`` is emitted per chat request, regardless of which pipeline
stage handled it. Events are dispatched through Python's stdlib ``logging``
module so additional sinks (Application Insights, OpenTelemetry, Log
Analytics, etc.) can be added later as handlers without touching call sites.

Today's sinks:

* Console (always on) — human-readable single-line format on stderr.
* Rotating JSON-lines file (opt-in) — machine-readable, one event per line,
  suitable for shipping to Log Analytics via the diagnostic settings on
  App Service or a sidecar log shipper.
* Application Insights (when ``APPLICATIONINSIGHTS_CONNECTION_STRING`` is set and
  ``audit_appinsights_enabled`` is true) — each event field rides along as an
  ``audit_``-prefixed scalar so the Azure Monitor OpenTelemetry handler exports
  it as a queryable ``customDimensions`` property in the ``traces`` table, e.g.
  ``traces | where customDimensions.audit_blocked_by != "none"``.

Prompt and response text are **only** captured when the operator explicitly
opts in (``AUDIT_LOG_INCLUDE_PROMPTS`` / ``AUDIT_LOG_INCLUDE_RESPONSES``).
The text fields are truncated to ``AUDIT_LOG_MAX_TEXT_CHARS`` to bound log
volume and limit blast radius if a verbose payload slips through redaction.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from typing import Any, Optional

from config import Settings


AUDIT_LOGGER_NAME = "tcai.audit"
_AUDIT_EVENT_KEY = "audit_event"

# AuditEvent fields that are not OpenTelemetry-scalar (str/int/bool/float) and
# must be coerced before they can ride along as App Insights customDimensions.
_LIST_FIELDS = {"redacted_fields"}


def _event_to_otel_attrs(event: "AuditEvent", **extra_scalars: Any) -> dict[str, Any]:
    """Flatten an ``AuditEvent`` into ``audit_``-prefixed scalar attributes.

    The Azure Monitor OpenTelemetry log handler maps non-standard ``LogRecord``
    attributes to App Insights ``customDimensions``, but only accepts scalar
    values (str/int/bool/float). The ``AuditEvent`` dataclass object itself is
    therefore dropped, so we spread its fields out here as individual scalars.

    * ``None`` values are omitted (the OTel exporter drops them anyway).
    * List fields (e.g. ``redacted_fields``) are joined into a comma string.
    * The ``audit_`` prefix avoids clashing with stdlib ``LogRecord`` reserved
      attribute names (so ``logging``'s ``extra`` collision check won't raise)
      and with attributes added by auto-instrumentation.
    """
    attrs: dict[str, Any] = {}
    for key, value in event.to_dict().items():
        if value is None:
            continue
        if key in _LIST_FIELDS:
            value = ",".join(map(str, value))
        attrs[f"audit_{key}"] = value
    for key, value in extra_scalars.items():
        if value is not None:
            attrs[f"audit_{key}"] = value
    return attrs


@dataclass
class AuditEvent:
    """Structured per-request audit record.

    Field names are kept stable across versions; new fields should be added
    rather than renaming existing ones so downstream log queries don't break.
    """

    event_type: str = "chat"
    user: str = "anonymous"
    # Immutable Entra object id captured alongside `user` (which is the
    # mutable UPN). Lets a future re-key job rewrite UPN changes safely.
    object_id: Optional[str] = None
    session_id: Optional[str] = None
    turn_index: Optional[int] = None
    model_id: str = ""
    deployment_name: str = ""
    # Which LLM access plane served the call: "control_plane". None for
    # requests blocked before the model was reached.
    backend: Optional[str] = None
    blocked_by: str = "none"
    reason: Optional[str] = None
    redacted_fields: list[str] = field(default_factory=list)
    jailbreak_detected: bool = False
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    attachment_count: int = 0
    attachment_bytes: int = 0
    # Session-scoped attachment library stats — separate from the per-turn
    # ephemeral ``attachment_count`` / ``attachment_bytes`` above so examiners
    # can see how much *persisted* context the model actually consumed.
    session_attachment_count: int = 0
    session_attachment_bytes_in_prompt: int = 0
    session_attachment_evicted_count: int = 0
    daily_used: Optional[int] = None
    daily_cap: Optional[int] = None
    monthly_used: Optional[int] = None
    monthly_cap: Optional[int] = None
    quota_warned: bool = False
    quota_blocked: bool = False
    prompt_text: Optional[str] = None
    response_text: Optional[str] = None
    prompt_truncated: bool = False
    response_truncated: bool = False
    timestamp: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class _JsonLineFormatter(logging.Formatter):
    """Serializes a log record carrying an ``AuditEvent`` to one JSON line."""

    def format(self, record: logging.LogRecord) -> str:
        event = getattr(record, _AUDIT_EVENT_KEY, None)
        if isinstance(event, AuditEvent):
            payload = event.to_dict()
        else:
            # Fall back to a generic shape so non-audit records (if any reach
            # this handler) are still parseable rather than crashing the
            # formatter.
            payload = {
                "event_type": "log",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "level": record.levelname,
                "message": record.getMessage(),
            }
        payload["level"] = record.levelname
        return json.dumps(payload, ensure_ascii=False, default=str)


class _HumanLineFormatter(logging.Formatter):
    """Compact key=value formatter for the console sink — preserves the
    legacy log shape so existing operators / grep recipes keep working."""

    def format(self, record: logging.LogRecord) -> str:
        event = getattr(record, _AUDIT_EVENT_KEY, None)
        if not isinstance(event, AuditEvent):
            return super().format(record)
        return (
            f"chat user={event.user} session={event.session_id or '-'} "
            f"turn={event.turn_index if event.turn_index is not None else '-'} "
            f"model={event.model_id} backend={event.backend or '-'} "
            f"blockedBy={event.blocked_by} reason={event.reason or ''} "
            f"redacted={','.join(event.redacted_fields)} "
            f"jb={event.jailbreak_detected} "
            f"ptok={event.prompt_tokens} ctok={event.completion_tokens} "
            f"att={event.attachment_count} attBytes={event.attachment_bytes} "
            f"sessAtt={event.session_attachment_count} "
            f"sessAttPromptBytes={event.session_attachment_bytes_in_prompt} "
            f"sessAttEvicted={event.session_attachment_evicted_count} "
            f"daily={event.daily_used}/{event.daily_cap} "
            f"monthly={event.monthly_used}/{event.monthly_cap} "
            f"qWarn={event.quota_warned} qBlock={event.quota_blocked}"
        )


def _truncate(text: Optional[str], max_chars: int) -> tuple[Optional[str], bool]:
    if text is None:
        return None, False
    if max_chars <= 0 or len(text) <= max_chars:
        return text, False
    return text[:max_chars] + "…[truncated]", True


class AuditLogger:
    """Thin facade over the configured ``tcai.audit`` logger.

    Keeps call sites free of formatter / handler details and centralizes the
    prompt/response gating logic so the privacy switch can't be bypassed by
    accident from an individual route.
    """

    def __init__(
        self,
        *,
        include_prompts: bool,
        include_responses: bool,
        max_text_chars: int,
        appinsights_enabled: bool = True,
    ) -> None:
        self._logger = logging.getLogger(AUDIT_LOGGER_NAME)
        self._include_prompts = include_prompts
        self._include_responses = include_responses
        self._max_text_chars = max_text_chars
        # When true, each event's fields are spread onto the LogRecord as
        # audit_-prefixed scalars so the Azure Monitor handler exports them as
        # queryable App Insights customDimensions. Independent of the file sink.
        self._appinsights_enabled = appinsights_enabled

    def log_chat(
        self,
        *,
        model_id: str,
        deployment_name: str,
        blocked_by: str,
        reason: Optional[str],
        backend: Optional[str] = None,
        redacted_fields: list[str],
        jailbreak_detected: bool,
        prompt_tokens: Optional[int],
        completion_tokens: Optional[int],
        attachment_count: int = 0,
        attachment_bytes: int = 0,
        session_attachment_count: int = 0,
        session_attachment_bytes_in_prompt: int = 0,
        session_attachment_evicted_count: int = 0,
        prompt_text: Optional[str] = None,
        response_text: Optional[str] = None,
        user: str = "anonymous",
        object_id: Optional[str] = None,
        session_id: Optional[str] = None,
        turn_index: Optional[int] = None,
        daily_used: Optional[int] = None,
        daily_cap: Optional[int] = None,
        monthly_used: Optional[int] = None,
        monthly_cap: Optional[int] = None,
        quota_warned: bool = False,
        quota_blocked: bool = False,
    ) -> None:
        prompt_payload: Optional[str] = None
        prompt_truncated = False
        if self._include_prompts:
            prompt_payload, prompt_truncated = _truncate(
                prompt_text, self._max_text_chars
            )

        response_payload: Optional[str] = None
        response_truncated = False
        if self._include_responses:
            response_payload, response_truncated = _truncate(
                response_text, self._max_text_chars
            )

        event = AuditEvent(
            user=user,
            object_id=object_id,
            session_id=session_id,
            turn_index=turn_index,
            model_id=model_id,
            deployment_name=deployment_name,
            backend=backend,
            blocked_by=blocked_by,
            reason=reason,
            redacted_fields=list(redacted_fields),
            jailbreak_detected=jailbreak_detected,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            attachment_count=attachment_count,
            attachment_bytes=attachment_bytes,
            session_attachment_count=session_attachment_count,
            session_attachment_bytes_in_prompt=session_attachment_bytes_in_prompt,
            session_attachment_evicted_count=session_attachment_evicted_count,
            daily_used=daily_used,
            daily_cap=daily_cap,
            monthly_used=monthly_used,
            monthly_cap=monthly_cap,
            quota_warned=quota_warned,
            quota_blocked=quota_blocked,
            prompt_text=prompt_payload,
            response_text=response_payload,
            prompt_truncated=prompt_truncated,
            response_truncated=response_truncated,
        )
        extra: dict[str, Any] = {_AUDIT_EVENT_KEY: event}
        if self._appinsights_enabled:
            extra.update(_event_to_otel_attrs(event))
        self._logger.info("chat", extra=extra)

    def log_session_event(
        self,
        *,
        action: str,  # "session.create" | "session.rename" | "session.delete"
                     # | "attachment.create" | "attachment.delete"
        user: str,
        session_id: str,
        object_id: Optional[str] = None,
        reason: Optional[str] = None,
        attachment_id: Optional[str] = None,
        attachment_name: Optional[str] = None,
        attachment_bytes: int = 0,
    ) -> None:
        event = AuditEvent(
            event_type=action,
            user=user,
            object_id=object_id,
            session_id=session_id,
            blocked_by="none",
            reason=reason,
            attachment_count=1 if attachment_id else 0,
            attachment_bytes=attachment_bytes,
        )
        # Stash the attachment id/name on the record so JSON-line sinks see
        # them without bloating the chat AuditEvent schema. The human formatter
        # ignores extras, which is fine — these are admin-style events.
        extra: dict[str, Any] = {_AUDIT_EVENT_KEY: event}
        if attachment_id:
            extra["attachment_id"] = attachment_id
        if attachment_name:
            extra["attachment_name"] = attachment_name
        if self._appinsights_enabled:
            # The attachment id/name aren't on the dataclass, so pass them
            # through as audit_attachment_id / audit_attachment_name too.
            extra.update(
                _event_to_otel_attrs(
                    event,
                    attachment_id=attachment_id,
                    attachment_name=attachment_name,
                )
            )
        self._logger.info(action, extra=extra)


def configure_audit_logger(settings: Settings) -> AuditLogger:
    """Wires up the ``tcai.audit`` logger per settings. Idempotent so it can
    be safely called on lifespan restart in tests / reload mode."""

    logger = logging.getLogger(AUDIT_LOGGER_NAME)
    logger.setLevel(logging.INFO)
    # Audit events are first-class — don't let them bubble up to the root
    # logger and get reformatted by the basicConfig handler.
    logger.propagate = False

    # Drop any handlers from a previous configure call so settings changes
    # actually take effect on reload.
    for h in list(logger.handlers):
        logger.removeHandler(h)
        try:
            h.close()
        except Exception:  # noqa: BLE001
            pass

    console = logging.StreamHandler()
    console.setFormatter(_HumanLineFormatter())
    logger.addHandler(console)

    if settings.audit_log_to_file:
        path = settings.audit_log_file_path
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        file_handler = RotatingFileHandler(
            path,
            maxBytes=settings.audit_log_file_max_bytes,
            backupCount=settings.audit_log_file_backup_count,
            encoding="utf-8",
        )
        file_handler.setFormatter(_JsonLineFormatter())
        logger.addHandler(file_handler)

    return AuditLogger(
        include_prompts=settings.audit_log_include_prompts,
        include_responses=settings.audit_log_include_responses,
        max_text_chars=settings.audit_log_max_text_chars,
        appinsights_enabled=settings.audit_appinsights_enabled,
    )


def shutdown_audit_logger() -> None:
    """Closes file handlers cleanly on app shutdown."""
    logger = logging.getLogger(AUDIT_LOGGER_NAME)
    for h in list(logger.handlers):
        logger.removeHandler(h)
        try:
            h.close()
        except Exception:  # noqa: BLE001
            pass
