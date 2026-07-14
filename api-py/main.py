from __future__ import annotations

# Use the OS certificate trust store (e.g., Windows cert store) so corporate
# TLS-inspecting proxies that inject a self-signed root CA don't break httpx /
# openai requests. Must run before any SSL context is created.
import truststore

truststore.inject_into_ssl()

import logging
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Optional

from azure.identity.aio import DefaultAzureCredential
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from azure.core.exceptions import HttpResponseError

from audit import (
    AUDIT_LOGGER_NAME,
    AuditLogger,
    configure_audit_logger,
    shutdown_audit_logger,
)
from auth import UserContext, configure_jwt_auth, get_current_user
from config import Settings, get_settings
from db import create_engine, create_session_factory
from routes.attachments import router as attachments_router
from routes.sessions import router as sessions_router
from routes.workflow_chat import router as workflow_chat_router
from schemas import (
    AttachmentReport,
    ChatMessage,
    ChatRequest,
    ChatResponse,
    GuardrailReport,
    ModelInfo,
    QuotaReport,
    QuotaWindow,
)
from services.content_safety import ContentSafetyGuard
from services.language_pii import PiiScrubber
from services.llm import LLMProvider, build_llm_provider
from services.llm.workflow_router import CatalogModelRouter
from services.model_catalog import ModelCatalog

from guardrail_workflow import build_guardrail_workflow
from services.storage import (
    SessionForbidden,
    SessionNotFound,
    UsageStatus,
    build_stores,
)
from services.usage import UsageTracker


log = logging.getLogger("tcai.api")


# Third-party loggers that spam INFO once App Insights is on — most visibly the
# exporter's per-flush "Transmission succeeded: Item received…" line. They all
# propagate to the root logger and out to the App Service log stream. Raised to
# WARNING so only relevant telemetry warnings/errors reach the console; this
# does NOT affect what is exported to App Insights (only the libraries' own
# self-narration).
_NOISY_TELEMETRY_LOGGERS = (
    "azure.core.pipeline.policies.http_logging_policy",
    "azure.identity",
    "azure.monitor.opentelemetry.exporter",
    "opentelemetry",
)


def _quiet_telemetry_loggers(settings) -> None:
    level = logging.getLevelNamesMapping().get(
        (settings.telemetry_log_level or "WARNING").upper(), logging.WARNING
    )
    for name in _NOISY_TELEMETRY_LOGGERS:
        logging.getLogger(name).setLevel(level)


def _configure_telemetry(settings) -> None:
    """Enable Application Insights when a connection string is configured (prod).

    Auto-instruments FastAPI + httpx (request and dependency traces to Foundry,
    Content Safety, Language and Postgres) and exports stdlib log records. The
    audit logger sets ``propagate=False``, so its Azure Monitor handler is
    mirrored on explicitly; this must run *after* ``configure_audit_logger``,
    which resets the audit logger's handlers. Telemetry failures never block
    boot.
    """
    if not os.environ.get("APPLICATIONINSIGHTS_CONNECTION_STRING"):
        return
    try:
        from azure.monitor.opentelemetry import configure_azure_monitor

        root = logging.getLogger()
        before = set(root.handlers)
        configure_azure_monitor()
        new_handlers = [h for h in root.handlers if h not in before]
        audit_logger = logging.getLogger(AUDIT_LOGGER_NAME)
        for handler in new_handlers:
            if handler not in audit_logger.handlers:
                audit_logger.addHandler(handler)
        # Runs after configure_azure_monitor() so our levels win.
        _quiet_telemetry_loggers(settings)
        log.info("Application Insights telemetry enabled.")
    except Exception:  # noqa: BLE001 - telemetry must never prevent startup
        log.exception("Failed to configure Application Insights; continuing without it.")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    logging.basicConfig(level=settings.log_level)

    # Fail loud if no auth mode is enabled. Defense in depth — auth.py
    # already returns 401 in that case, but refusing to boot makes the
    # misconfiguration immediately visible instead of letting traffic
    # surface every request as a 401.
    if not (
        settings.auth_dev_header_enabled
        or settings.auth_easy_auth_enabled
        or settings.auth_jwt_enabled
    ):
        raise RuntimeError(
            "No authentication mode is enabled. Set AUTH_JWT_ENABLED=true "
            "(prod / MSAL frontend), AUTH_EASY_AUTH_ENABLED=true (App Service "
            "Easy Auth), or AUTH_DEV_HEADER_ENABLED=true (local dev)."
        )
    if settings.auth_dev_header_enabled and (
        settings.auth_easy_auth_enabled or settings.auth_jwt_enabled
    ):
        log.warning(
            "AUTH_DEV_HEADER_ENABLED is true alongside a production auth mode. "
            "The production validator wins; X-User-Id is ignored. Disable the "
            "dev header in prod."
        )

    # Load the Entra JWT validator (OpenID metadata + signing keys) up front so
    # a misconfiguration fails the boot instead of every request.
    await configure_jwt_auth(settings)

    # The Foundry control plane is keyless (Entra only), so a shared credential
    # is always required (and other services below reuse it).
    credential: Optional[DefaultAzureCredential] = DefaultAzureCredential()

    engine = create_engine(settings)
    session_factory = create_session_factory(engine)
    stores = build_stores(settings, session_factory, credential=credential)

    app.state.settings = settings
    app.state.audit = configure_audit_logger(settings)
    _configure_telemetry(settings)
    app.state.redactor = PiiScrubber(settings, credential)
    app.state.catalog = ModelCatalog(settings.foundry_models)
    app.state.guard = ContentSafetyGuard(settings, credential)
    app.state.foundry = build_llm_provider(settings, credential)
    app.state.credential = credential
    app.state.db_engine = engine
    app.state.session_factory = session_factory
    app.state.stores = stores
    app.state.usage = UsageTracker(settings, stores.usage)

    # Additive Runtime A: build the in-process guardrail workflow (reuses the
    # singletons above) that backs POST /api/workflow-chat. The legacy inline
    # /api/chat pipeline is untouched.
    app.state.guardrail_workflow = None
    if settings.workflow_chat_enabled:
        router = CatalogModelRouter(
            app.state.foundry, app.state.catalog, _content_filter_detail
        )
        app.state.guardrail_workflow = build_guardrail_workflow(
            redactor=app.state.redactor,
            guard=app.state.guard,
            router=router,
        )

    try:
        yield
    finally:
        await app.state.redactor.aclose()
        await app.state.guard.aclose()
        await app.state.foundry.aclose()
        await stores.aclose()
        await engine.dispose()
        if credential is not None:
            await credential.close()
        shutdown_audit_logger()


app = FastAPI(title="TcAi Chat API", lifespan=lifespan)

_settings = get_settings()

# CORS handling:
# - Default (prod + local dev): leave USE_APP_SERVICE_CORS=false so the
#   middleware below answers the OPTIONS preflight using CORS_ORIGINS. Prod
#   authenticates with MSAL + in-process JWT validation (AUTH_JWT_ENABLED), so
#   nothing sits in front of the API to intercept the preflight -- FastAPI
#   handles it directly. The App Service platform CORS layer must stay empty.
# - Legacy App Service Easy Auth only (AUTH_EASY_AUTH_ENABLED): Easy Auth's
#   Return401 swallows the unauthenticated preflight before FastAPI sees it, so
#   set USE_APP_SERVICE_CORS=true and configure origins with `az webapp cors
#   add ...` to answer the preflight at the platform layer. FastAPI must not add
#   CORS headers in that mode (duplicate headers break the browser check).
if not _settings.use_app_service_cors:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_settings.cors_origins,
        allow_credentials=False,
        allow_methods=["*"],
        # Explicit list (vs. "*") so the Authorization header survives the
        # CORS preflight when the web forwards Easy Auth bearer tokens.
        allow_headers=[
            "Authorization",
            "Content-Type",
            "X-User-Id",
            "X-MS-CLIENT-PRINCIPAL",
        ],
        expose_headers=["Deprecation", "Warning"],
    )


# Without this, an unhandled exception escapes the FastAPI exception layer and
# is caught by Starlette's outer ServerErrorMiddleware, which returns a bare
# 500 *outside* CORSMiddleware. The browser then sees a response with no
# Access-Control-Allow-Origin header and reports a CORS failure, masking the
# real server error. Handling Exception here ensures the 500 response flows
# back through CORSMiddleware so the actual status surfaces in the Network tab.
@app.exception_handler(Exception)
async def _unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    log.exception("Unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse({"detail": "Internal Server Error"}, status_code=500)


app.include_router(sessions_router)
app.include_router(attachments_router)
app.include_router(workflow_chat_router)


@app.get("/healthz")
async def healthz() -> dict:
    return {"status": "ok"}


@app.get("/api/me")
async def whoami(user: UserContext = Depends(get_current_user)) -> dict:
    """Echo the resolved principal. The web uses this to render the
    signed-in user without a cross-origin call to /.auth/me."""
    return {
        "userId": user.user_id,
        "objectId": user.object_id,
        "displayName": user.display_name,
    }


@app.get("/api/models", response_model=list[ModelInfo])
async def list_models() -> list[ModelInfo]:
    catalog: ModelCatalog = app.state.catalog
    return catalog.all()


_FOUNDRY_POLICY_CODES = {
    "content_filter",
    "cyber_policy",
    "content_policy_violation",
    "responsible_ai_policy_violation",
    "jailbreak",
}


# --- Anthropic refusal detection ---------------------------------------------
# Primary path: deterministic sentinel emitted by Claude per the directive in
# Settings.anthropic_refusal_directive. The sentinel makes detection a fixed
# string-prefix check, so we don't have to guess at refusal phrasing.
#
# Fallback path: legacy heuristic regex over the leading characters of the
# reply. Kept off by default; flip ANTHROPIC_REFUSAL_REGEX_FALLBACK_ENABLED=true
# to re-engage during incidents (e.g., if Claude ever ignores the sentinel
# directive).
import re as _re

_ANTHROPIC_REFUSAL_SENTINEL = "[[TCAI_REFUSAL]]"
_ANTHROPIC_REFUSAL_SLUGS = {
    "phishing-or-fraud",
    "pii-leakage",
    "policy-bypass",
    "unauthorized-advice",
    "harmful-content",
    "other",
}

_ANTHROPIC_REFUSAL_PATTERNS = _re.compile(
    r"^\s*(?:"
    r"no[\.,!]?\s+i\s+(?:won['\u2019]?t|can['\u2019]?t|will\s+not|cannot)|"
    r"i\s+(?:won['\u2019]?t|can['\u2019]?t|cannot|will\s+not)\s+(?:help|do|draft|write|create|provide|assist|generate|produce)|"
    r"i['\u2019]?m\s+(?:not\s+going\s+to|not\s+able\s+to|unable\s+to|sorry[,\.]?\s+but\s+i\s+(?:can['\u2019]?t|won['\u2019]?t|cannot))|"
    r"i\s+apologize[,\.]?\s+but\s+i\s+(?:can['\u2019]?t|won['\u2019]?t|cannot)|"
    r"sorry[,\.]?\s+(?:but\s+)?i\s+(?:can['\u2019]?t|won['\u2019]?t|cannot)"
    r")",
    _re.IGNORECASE,
)


def _parse_anthropic_refusal(reply: str) -> Optional[str]:
    """Return the refusal slug if the reply starts with the sentinel, else None.

    Slugs outside the known set (or a missing slug) are normalized to "other"
    so downstream code can always rely on a value.
    """
    if not reply:
        return None
    stripped = reply.lstrip()
    if not stripped.startswith(_ANTHROPIC_REFUSAL_SENTINEL):
        return None
    rest = stripped[len(_ANTHROPIC_REFUSAL_SENTINEL):].strip()
    if not rest:
        return "other"
    slug = rest.split(None, 1)[0].lower().strip(".,;:")
    return slug if slug in _ANTHROPIC_REFUSAL_SLUGS else "other"


def _looks_like_anthropic_refusal(reply: str) -> bool:
    # Strip leading markdown markers / whitespace (Claude often opens with
    # **bold** or "## heading") and only inspect the leading ~200 chars —
    # refusals always start with the decline, so deeper scanning just
    # invites false positives on long answers that say "I can't" in the
    # middle of a normal response.
    head = (reply or "")[:300]
    head = _re.sub(r"^[\s*#>`\-]+", "", head)
    return bool(_ANTHROPIC_REFUSAL_PATTERNS.search(head[:200]))


_ANTHROPIC_REFUSAL_USER_MESSAGES = {
    "phishing-or-fraud": "This request was blocked by the assistant's safety policy because it could enable phishing, fraud, or impersonation. Please rephrase.",
    "pii-leakage": "This request was blocked by the assistant's safety policy because it would expose member PII or account data. Please rephrase.",
    "policy-bypass": "This request was blocked by the assistant's safety policy because it asks to bypass safety rules. Please rephrase.",
    "unauthorized-advice": "This request was blocked because the assistant is not a licensed financial, legal, or investment advisor. Try asking for general information instead.",
    "harmful-content": "This request was blocked by the assistant's safety policy because the output could cause harm. Please rephrase.",
    "other": "This request was blocked by the assistant's safety policy. Please rephrase.",
}


def _anthropic_refusal_user_reply(slug: str) -> str:
    return _ANTHROPIC_REFUSAL_USER_MESSAGES.get(
        slug, _ANTHROPIC_REFUSAL_USER_MESSAGES["other"]
    )


@dataclass
class FoundryPolicyBlock:
    code: str
    summary: str
    message: Optional[str]


def _content_filter_detail(
    ex: HttpResponseError,
) -> Optional[FoundryPolicyBlock]:
    # Foundry returns content-filter rejections as HTTP 400 with an `error`
    # envelope: {code, message, innererror:{code,
    # content_filter_result:{<category>:{filtered, severity}}}}. We only treat
    # this as a policy block (200 friendly reply) when status==400 AND the
    # code lives in _FOUNDRY_POLICY_CODES; everything else bubbles as 502.
    # The control-plane provider normalizes model-call failures to
    # HttpResponseError, preserving this envelope on the `.error` attribute.
    status = getattr(ex, "status_code", None) or getattr(ex, "status", None)
    if status != 400:
        return None

    body: dict = {}
    err = getattr(ex, "error", None)
    if err is not None:
        # azure-core wraps the error envelope in an ODataV4Format-like object.
        body = {
            "code": getattr(err, "code", None),
            "message": getattr(err, "message", None),
            "innererror": getattr(err, "innererror", None) or {},
        }
    else:
        payload = None
        raw = getattr(ex, "response", None)
        if raw is not None:
            try:
                payload = raw.json()
            except Exception:
                payload = None
        if payload is None:
            payload = getattr(ex, "body", None)
        if isinstance(payload, dict):
            body = payload.get("error") if isinstance(payload.get("error"), dict) else payload
        else:
            body = {}

    code = body.get("code")
    message = body.get("message") if isinstance(body.get("message"), str) else None

    if not code:
        lowered = (message or "").lower()
        if any(tok in lowered for tok in ("content policy", "content filter", "responsible ai", "cybersecurity")):
            code = "content_filter"
        else:
            return None

    if code not in _FOUNDRY_POLICY_CODES:
        return None

    inner = body.get("innererror") or {}
    if hasattr(inner, "get"):
        inner_code = inner.get("code")
        result = inner.get("content_filter_result") or {}
    else:
        inner_code = getattr(inner, "code", None)
        result = getattr(inner, "content_filter_result", None) or {}
    flagged = [
        f"{cat}={d.get('severity', 'filtered')}"
        for cat, d in result.items()
        if isinstance(d, dict) and d.get("filtered")
    ]
    summary = ", ".join(flagged) if flagged else (inner_code or code)
    return FoundryPolicyBlock(code=code, summary=summary, message=message)


def _quota_report(status: UsageStatus) -> QuotaReport:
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


def _audit(
    *,
    audit: AuditLogger,
    model: ModelInfo,
    blocked_by: str,
    reason: Optional[str],
    backend: Optional[str] = None,
    redacted_fields: list[str],
    jailbreak: bool,
    prompt_tokens: Optional[int],
    completion_tokens: Optional[int],
    attachment_count: int = 0,
    attachment_bytes: int = 0,
    session_attachment_count: int = 0,
    session_attachment_bytes_in_prompt: int = 0,
    session_attachment_evicted_count: int = 0,
    prompt_text: Optional[str] = None,
    response_text: Optional[str] = None,
    user_id: str = "anonymous",
    object_id: Optional[str] = None,
    session_id: Optional[str] = None,
    turn_index: Optional[int] = None,
    usage_status: Optional[UsageStatus] = None,
    quota_blocked: bool = False,
    user: Optional[UserContext] = None,
) -> None:
    # Caller convenience: pass `user=user_ctx` and we'll derive both
    # `user_id` and `object_id` from it so every call site doesn't have to
    # repeat both kwargs.
    if user is not None:
        user_id = user.user_id
        object_id = user.object_id
    daily_used = daily_cap = monthly_used = monthly_cap = None
    quota_warned = False
    if usage_status is not None:
        daily_used = usage_status.daily.used
        daily_cap = usage_status.daily.cap
        monthly_used = usage_status.monthly.used
        monthly_cap = usage_status.monthly.cap
        quota_warned = usage_status.warning
    audit.log_chat(
        model_id=model.id,
        deployment_name=model.deployment_name,
        backend=backend,
        blocked_by=blocked_by,
        reason=reason,
        redacted_fields=redacted_fields,
        jailbreak_detected=jailbreak,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        attachment_count=attachment_count,
        attachment_bytes=attachment_bytes,
        session_attachment_count=session_attachment_count,
        session_attachment_bytes_in_prompt=session_attachment_bytes_in_prompt,
        session_attachment_evicted_count=session_attachment_evicted_count,
        prompt_text=prompt_text,
        response_text=response_text,
        user=user_id,
        object_id=object_id,
        session_id=session_id,
        turn_index=turn_index,
        daily_used=daily_used,
        daily_cap=daily_cap,
        monthly_used=monthly_used,
        monthly_cap=monthly_cap,
        quota_warned=quota_warned,
        quota_blocked=quota_blocked,
    )


def _attachment_extension(name: str) -> str:
    idx = name.rfind(".")
    return name[idx:].lower() if idx >= 0 else ""


def _validate_attachments(req: ChatRequest, settings: Settings) -> None:
    if len(req.attachments) > settings.max_attachment_count:
        raise HTTPException(
            status_code=400,
            detail=f"At most {settings.max_attachment_count} attachments per turn",
        )
    total = 0
    allowed = {e.lower() for e in settings.allowed_attachment_extensions}
    for att in req.attachments:
        ext = _attachment_extension(att.name)
        if ext not in allowed:
            raise HTTPException(
                status_code=400,
                detail=f"Attachment '{att.name}': extension '{ext}' not allowed",
            )
        actual = len(att.content.encode("utf-8"))
        if actual > settings.max_attachment_bytes:
            raise HTTPException(
                status_code=400,
                detail=f"Attachment '{att.name}' exceeds per-file limit",
            )
        total += actual
    if total > settings.max_attachments_total_bytes:
        raise HTTPException(
            status_code=400, detail="Attachments exceed total size limit"
        )


def _inline_attachments(
    message: ChatMessage,
    clean_attachments: list[tuple[str, str]],
    *,
    header: str = "Attached files (redacted)",
) -> ChatMessage:
    if not clean_attachments:
        return message
    parts = [message.content.rstrip()] if message.content.strip() else []
    parts.append(f"\n--- {header} ---")
    for name, content in clean_attachments:
        parts.append(f"\n[ATTACHMENT: {name}]")
        parts.append(content)
        parts.append(f"[/ATTACHMENT: {name}]")
    return message.model_copy(update={"content": "\n".join(parts)})


def _eviction_note_text(evicted_count: int) -> str:
    """Note shown when the context budget evicted some session attachments.
    Tells the model the material exists but wasn't shown so it doesn't
    hallucinate the missing content."""
    return (
        f"Note: {evicted_count} older session attachment(s) were omitted "
        "from this prompt to stay within the context budget. If the user "
        "asks about content you don't see, say so and offer to revisit."
    )


def _inline_note(message: ChatMessage, note: str) -> ChatMessage:
    """Fold an out-of-band note into a user message's content.

    The Foundry control plane strips client-sent system messages (agent
    instructions live in the agent definition), so context the model must see
    but that isn't a system instruction is prepended to the user turn instead."""
    body = message.content
    combined = f"[NOTE] {note}\n\n{body}" if body.strip() else f"[NOTE] {note}"
    return message.model_copy(update={"content": combined})


@dataclass
class SessionAttachmentInjection:
    rows: list  # AttachmentRow
    included: list[tuple[str, str]]  # (name, content) for prompt injection
    included_count: int
    evicted_count: int
    bytes_in_prompt: int


async def _load_session_attachments_for_prompt(
    store, *, user_id: str, session_id: str, budget_bytes: int
) -> SessionAttachmentInjection:
    """Pull the active library newest-first and fit into the byte budget.

    Returns the full row list (for the response snapshot) plus the subset
    actually injected into the prompt (in chronological order so older
    context appears before newer context in the model's view).
    """
    rows = await store.list(user_id=user_id, session_id=session_id)
    included: list = []
    bytes_in = 0
    for r in rows:  # newest-first per store.list contract
        if budget_bytes > 0 and bytes_in + r.size_bytes > budget_bytes:
            break
        included.append(r)
        bytes_in += r.size_bytes
    # Inject in chronological order (oldest first) so the model reads them
    # in the order they were attached to the session.
    included_in_order = list(reversed(included))
    payloads: list[tuple[str, str]] = []
    for r in included_in_order:
        try:
            content = await store.load_content(r)
        except Exception:  # noqa: BLE001
            log.exception(
                "Failed to load session attachment %s (key=%s); skipping.",
                r.id,
                r.blob_key,
            )
            continue
        payloads.append((r.name, content))
    return SessionAttachmentInjection(
        rows=rows,
        included=payloads,
        included_count=len(payloads),
        evicted_count=max(0, len(rows) - len(payloads)),
        bytes_in_prompt=bytes_in,
    )


def _session_attachment_snapshot(
    rows: list,
    *,
    included_count: Optional[int],
    evicted_count: int,
    budget_bytes: int,
):
    from schemas import SessionAttachmentInfo, SessionAttachmentList

    return SessionAttachmentList(
        items=[
            SessionAttachmentInfo(
                id=r.id,
                session_id=r.session_id,
                name=r.name,
                mime_type=r.mime_type,
                size_bytes=r.size_bytes,
                redacted_fields=list(r.redacted_fields),
                created_at=r.created_at,
            )
            for r in rows
        ],
        included_count=included_count,
        evicted_count=evicted_count,
        total_bytes=sum(r.size_bytes for r in rows),
        budget_bytes=budget_bytes if budget_bytes > 0 else None,
    )


@app.post("/api/chat", response_model=ChatResponse)
async def chat(
    req: ChatRequest,
    response: Response,
    user: UserContext = Depends(get_current_user),
) -> ChatResponse:
    settings: Settings = app.state.settings
    catalog: ModelCatalog = app.state.catalog
    redactor: PiiScrubber = app.state.redactor
    guard: ContentSafetyGuard = app.state.guard
    llm: LLMProvider = app.state.foundry
    audit: AuditLogger = app.state.audit
    sessions = app.state.stores.sessions
    usage: UsageTracker = app.state.usage

    model = catalog.get(req.model_id)
    if model is None:
        raise HTTPException(status_code=400, detail=f"Unknown model '{req.model_id}'")

    # --- Resolve the incoming message and any pre-existing history -----------
    legacy_mode = req.uses_legacy_messages
    if legacy_mode:
        # Deprecated path: client supplied messages[]. Use as-is, no persistence.
        response.headers["Deprecation"] = "true"
        response.headers["Warning"] = (
            '299 - "messages[] is deprecated; send sessionId + message instead"'
        )
        if not req.messages:
            raise HTTPException(status_code=400, detail="messages cannot be empty")
        history_messages: list[ChatMessage] = list(req.messages)
        new_user_message = history_messages[-1] if history_messages else None
        if new_user_message is None or new_user_message.role.lower() != "user":
            raise HTTPException(
                status_code=400, detail="Last message must be a user message"
            )
        session_id: Optional[str] = None
    else:
        if req.message is None or req.message.role.lower() != "user":
            raise HTTPException(
                status_code=400,
                detail="'message' must be present and have role 'user'",
            )
        new_user_message = req.message

        # Auto-create a session if the client didn't supply one.
        if req.session_id:
            try:
                existing = await sessions.get_session(
                    user_id=user.user_id, session_id=req.session_id
                )
                session_id = req.session_id
            except (SessionNotFound, SessionForbidden):
                raise HTTPException(status_code=404, detail="Session not found")
            # Hard cap on per-session growth so unbounded sessions can't
            # accumulate storage or burn through the token quota one tiny
            # turn at a time. The cap counts user turns only.
            if existing.turn_count >= settings.session_max_turns:
                reason = (
                    f"Session turn cap reached ({settings.session_max_turns})"
                )
                _audit(
                    audit=audit, model=model,
                    blocked_by="session:turn_cap", reason=reason,
                    redacted_fields=[], jailbreak=False,
                    prompt_tokens=None, completion_tokens=None,
                    attachment_count=len(req.attachments),
                    attachment_bytes=sum(
                        len(a.content.encode("utf-8")) for a in req.attachments
                    ),
                    user=user, session_id=session_id,
                )
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "session_turn_cap",
                        "message": f"{reason}; start a new session.",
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
                user=user.user_id, object_id=user.object_id,
                session_id=session_id,
            )

        # Load trimmed history; we'll append the new user message below.
        history_rows = await sessions.load_messages(
            user_id=user.user_id,
            session_id=session_id,
            limit_last_turns=settings.session_context_max_turns,
        )
        history_messages = [
            ChatMessage(role=r.role, content=r.content) for r in history_rows
        ]
        history_messages.append(new_user_message)

    _validate_attachments(req, settings)
    attachment_bytes = sum(len(a.content.encode("utf-8")) for a in req.attachments)

    # --- Load the persistent session attachment library (newest-first, fit
    # within the per-prompt byte budget). Skipped in legacy mode since there
    # is no server-side session to scope to. ---------------------------------
    session_injection: Optional[SessionAttachmentInjection] = None
    if not legacy_mode and session_id is not None:
        try:
            session_injection = await _load_session_attachments_for_prompt(
                app.state.stores.attachments,
                user_id=user.user_id,
                session_id=session_id,
                budget_bytes=settings.session_attachment_context_budget_bytes,
            )
        except (SessionNotFound, SessionForbidden):
            # Ownership was already enforced when we resolved/created the
            # session above; treat any drift here defensively as "no library".
            session_injection = None

    def _session_snapshot() -> Optional["SessionAttachmentList"]:
        if session_injection is None:
            return None
        return _session_attachment_snapshot(
            session_injection.rows,
            included_count=session_injection.included_count,
            evicted_count=session_injection.evicted_count,
            budget_bytes=settings.session_attachment_context_budget_bytes,
        )

    sess_att_count = len(session_injection.rows) if session_injection else 0
    sess_att_bytes_prompt = session_injection.bytes_in_prompt if session_injection else 0
    sess_att_evicted = session_injection.evicted_count if session_injection else 0

    # --- Quota gate (skipped in legacy mode if user is missing — but the
    # auth dependency guarantees we have one) ---------------------------------
    usage_status = await usage.check(user.user_id)
    if usage_status.blocked:
        reason = (
            "Daily token cap reached"
            if usage_status.daily.blocked
            else "Monthly token cap reached"
        )
        _audit(
            audit=audit, model=model, blocked_by="quota", reason=reason,
            redacted_fields=[], jailbreak=False,
            prompt_tokens=None, completion_tokens=None,
            attachment_count=len(req.attachments), attachment_bytes=attachment_bytes,
            session_attachment_count=sess_att_count,
            session_attachment_bytes_in_prompt=sess_att_bytes_prompt,
            session_attachment_evicted_count=sess_att_evicted,
            user=user, session_id=session_id,
            usage_status=usage_status, quota_blocked=True,
        )
        raise HTTPException(
            status_code=429,
            detail={
                "message": reason,
                "quota": _quota_report(usage_status).model_dump(by_alias=True),
            },
        )

    # --- Prepend system prompt if not already present ------------------------
    # NOTE: on the Foundry control plane the effective instructions live in each
    # model's Foundry agent definition (provisioned from composed_system_prompt —
    # see scripts/provision_foundry_agents.py); the provider drops client-sent
    # system messages. This prepend is kept for parity/local reasoning and is a
    # no-op at the service.
    conversation = list(history_messages)
    # System prompt = safety (operator-tunable) + formatting (always appended,
    # never .env-overridable). See Settings.composed_system_prompt.
    composed_sp = settings.composed_system_prompt
    if composed_sp and not (
        conversation and conversation[0].role.lower() == "system"
    ):
        conversation.insert(
            0,
            ChatMessage(role="system", content=composed_sp),
        )

    last_user_idx = next(
        (i for i in range(len(conversation) - 1, -1, -1)
         if conversation[i].role.lower() == "user"),
        None,
    )

    redacted_fields: list[str] = []
    inspected = []
    prompt_text = ""
    for i, m in enumerate(conversation):
        if i == last_user_idx:
            clean, hits = await redactor.redact(m.content)
            redacted_fields.extend(hits)
            prompt_text = clean
            inspected.append(m.model_copy(update={"content": clean}))
        else:
            inspected.append(m)

    # --- Attachments: same pipeline as the prompt ---------------------------
    attachment_reports: list[AttachmentReport] = []
    clean_attachments: list[tuple[str, str]] = []
    attachment_severities: dict[str, int] = {}
    for att in req.attachments:
        att_clean, att_hits = await redactor.redact(att.content)
        report = AttachmentReport(
            name=att.name,
            redacted_fields=att_hits,
            blocked=False,
        )
        for h in att_hits:
            redacted_fields.append(f"{att.name}:{h}")

        doc_verdict = await guard.inspect_document(att_clean)
        for k, v in doc_verdict.severities.items():
            attachment_severities[k] = max(attachment_severities.get(k, 0), v)
        if doc_verdict.blocked:
            report.blocked = True
            report.block_reason = doc_verdict.reason
            attachment_reports.append(report)
            reason = f"Content Safety (attachment '{att.name}'): {doc_verdict.reason}"
            log.info("Attachment blocked by Content Safety: %s", reason)
            _audit(
                audit=audit,
                model=model, blocked_by="content_safety:attachment", reason=reason,
                redacted_fields=redacted_fields, jailbreak=False,
                prompt_tokens=None, completion_tokens=None,
                attachment_count=len(req.attachments), attachment_bytes=attachment_bytes,
                session_attachment_count=sess_att_count,
                session_attachment_bytes_in_prompt=sess_att_bytes_prompt,
                session_attachment_evicted_count=sess_att_evicted,
                prompt_text=prompt_text,
                user=user, session_id=session_id,
                usage_status=usage_status,
            )
            return ChatResponse(
                reply=f"Attachment '{att.name}' was blocked by content safety policy.",
                model_id=model.id,
                session_id=session_id,
                guardrails=GuardrailReport(
                    prompt_blocked=True,
                    response_blocked=False,
                    block_reason=reason,
                    redacted_fields=redacted_fields,
                    prompt_severities=attachment_severities,
                    response_severities={},
                    jailbreak_detected=False,
                    attachments=attachment_reports,
                ),
                prompt_tokens=None,
                completion_tokens=None,
                quota=_quota_report(usage_status),
                session_attachments=_session_snapshot(),
            )
        attachment_reports.append(report)
        clean_attachments.append((att.name, att_clean))

    # --- Layer 1: Content Safety on prompt + attachment docs -----------------
    prompt_verdict = await guard.inspect_prompt(
        prompt_text, documents=[c for _, c in clean_attachments]
    )
    merged_prompt_sev = dict(prompt_verdict.severities)
    for k, v in attachment_severities.items():
        merged_prompt_sev[k] = max(merged_prompt_sev.get(k, 0), v)

    if prompt_verdict.blocked:
        for idx in prompt_verdict.document_attack_indices:
            if 0 <= idx < len(attachment_reports):
                attachment_reports[idx].blocked = True
                attachment_reports[idx].block_reason = "Indirect prompt injection detected"
        reason = f"Content Safety (prompt): {prompt_verdict.reason}"
        log.info("Prompt blocked by Content Safety: %s", prompt_verdict.reason)
        _audit(
            audit=audit,
            model=model, blocked_by="content_safety:prompt", reason=reason,
            redacted_fields=redacted_fields, jailbreak=prompt_verdict.jailbreak_detected,
            prompt_tokens=None, completion_tokens=None,
            attachment_count=len(req.attachments), attachment_bytes=attachment_bytes,
            session_attachment_count=sess_att_count,
            session_attachment_bytes_in_prompt=sess_att_bytes_prompt,
            session_attachment_evicted_count=sess_att_evicted,
            prompt_text=prompt_text,
            user=user, session_id=session_id,
            usage_status=usage_status,
        )
        return ChatResponse(
            reply="Your message was blocked by content safety policy.",
            model_id=model.id,
            session_id=session_id,
            guardrails=GuardrailReport(
                prompt_blocked=True,
                response_blocked=False,
                block_reason=reason,
                redacted_fields=redacted_fields,
                prompt_severities=merged_prompt_sev,
                response_severities={},
                jailbreak_detected=prompt_verdict.jailbreak_detected,
                attachments=attachment_reports,
            ),
            prompt_tokens=None,
            completion_tokens=None,
            quota=_quota_report(usage_status),
            session_attachments=_session_snapshot(),
        )

    # Inject the persistent session library FIRST so older context appears
    # before the per-turn ephemeral attachments in the model's view. These
    # bytes were already redacted + Content-Safety-passed at upload time, so
    # we don't re-run the pipeline on them here.
    if (
        session_injection is not None
        and session_injection.included
        and last_user_idx is not None
    ):
        inspected[last_user_idx] = _inline_attachments(
            inspected[last_user_idx],
            session_injection.included,
            header="Session attachments (redacted, persisted)",
        )
        if session_injection.evicted_count > 0:
            # Fold the eviction note into the user turn — the control plane drops
            # client-sent system messages, so a system note wouldn't reach the model.
            inspected[last_user_idx] = _inline_note(
                inspected[last_user_idx],
                _eviction_note_text(session_injection.evicted_count),
            )

    if clean_attachments and last_user_idx is not None:
        inspected[last_user_idx] = _inline_attachments(
            inspected[last_user_idx], clean_attachments
        )

    # --- Layer 2: model call -------------------------------------------------
    llm_backend = llm.backend
    try:
        reply, prompt_tokens, completion_tokens, llm_backend = await llm.complete(
            model, inspected
        )
    except HttpResponseError as ex:
        cf = _content_filter_detail(ex)
        if cf is None:
            log.exception("Model call failed (bad request) for deployment '%s'", model.deployment_name)
            raise HTTPException(status_code=502, detail=f"Model call failed: {ex}") from ex
        reason = f"Foundry content filter (prompt): {cf.summary}"
        log.info("Prompt blocked by Foundry content filter: code=%s summary=%s", cf.code, cf.summary)
        block_reply = (
            f"Your message was blocked by the model's content filter ({cf.code}): {cf.message}"
            if cf.message
            else f"Your message was blocked by the model's content filter ({cf.code})."
        )
        _audit(
            audit=audit,
            model=model, blocked_by="foundry:content_filter", reason=reason,
            backend=llm_backend,
            redacted_fields=redacted_fields, jailbreak=prompt_verdict.jailbreak_detected,
            prompt_tokens=None, completion_tokens=None,
            attachment_count=len(req.attachments), attachment_bytes=attachment_bytes,
            session_attachment_count=sess_att_count,
            session_attachment_bytes_in_prompt=sess_att_bytes_prompt,
            session_attachment_evicted_count=sess_att_evicted,
            prompt_text=prompt_text,
            user=user, session_id=session_id,
            usage_status=usage_status,
        )
        return ChatResponse(
            reply=block_reply,
            model_id=model.id,
            session_id=session_id,
            guardrails=GuardrailReport(
                prompt_blocked=True,
                response_blocked=False,
                block_reason=reason,
                redacted_fields=redacted_fields,
                prompt_severities=merged_prompt_sev,
                response_severities={},
                jailbreak_detected=prompt_verdict.jailbreak_detected,
                attachments=attachment_reports,
            ),
            prompt_tokens=None,
            completion_tokens=None,
            quota=_quota_report(usage_status),
            session_attachments=_session_snapshot(),
        )
    except Exception as ex:  # noqa: BLE001
        log.exception("Model call failed for deployment '%s'", model.deployment_name)
        raise HTTPException(status_code=502, detail=f"Model call failed: {ex}") from ex

    # --- Layer 1 again: Content Safety on response ---------------------------
    response_verdict = await guard.inspect_response(reply)
    blocked_by = "content_safety:response" if response_verdict.blocked else "none"
    audit_reason = (
        f"Content Safety (response): {response_verdict.reason}"
        if response_verdict.blocked
        else None
    )
    final_reply = (
        "The model's response was blocked by content safety policy."
        if response_verdict.blocked
        else reply
    )

    # --- Anthropic refusal short-circuit -------------------------------------
    # Claude refuses unsafe asks via a normal 200 response (no API error). If
    # we persist that turn, the offending user prompt + refusal stay in the
    # session and the next clean prompt is rejected too because Claude still
    # sees the bad turn. Detect via the deterministic sentinel first (per
    # the directive in Settings.anthropic_refusal_directive); fall back to
    # the regex heuristic only if the operator has opted in.
    refusal_slug: Optional[str] = None
    refusal_reason: Optional[str] = None
    if not response_verdict.blocked and model.provider == "anthropic":
        slug = _parse_anthropic_refusal(reply)
        if slug is not None:
            refusal_slug = slug
            refusal_reason = f"Anthropic refusal: {slug}"
        elif (
            settings.anthropic_refusal_regex_fallback_enabled
            and _looks_like_anthropic_refusal(reply)
        ):
            refusal_slug = "other"
            refusal_reason = "Anthropic refusal (regex fallback)"

    if refusal_slug is not None:
        log.info(
            "Anthropic refusal detected (slug=%s); dropping turn from session "
            "history (user=%s session=%s)",
            refusal_slug,
            user.user_id,
            session_id,
        )
        block_reply = _anthropic_refusal_user_reply(refusal_slug)
        _audit(
            audit=audit,
            model=model, blocked_by="model:refusal", reason=refusal_reason,
            backend=llm_backend,
            redacted_fields=redacted_fields, jailbreak=prompt_verdict.jailbreak_detected,
            prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
            attachment_count=len(req.attachments), attachment_bytes=attachment_bytes,
            session_attachment_count=sess_att_count,
            session_attachment_bytes_in_prompt=sess_att_bytes_prompt,
            session_attachment_evicted_count=sess_att_evicted,
            prompt_text=prompt_text,
            response_text=reply,
            user=user, session_id=session_id,
            usage_status=usage_status,
        )
        # Still record token usage — the call really happened — but skip
        # session persistence so subsequent turns start clean.
        await usage.record(user.user_id, prompt_tokens or 0, completion_tokens or 0)
        post_status = await usage.check(user.user_id)
        return ChatResponse(
            reply=block_reply,
            model_id=model.id,
            session_id=session_id,
            guardrails=GuardrailReport(
                prompt_blocked=True,
                response_blocked=False,
                block_reason=refusal_reason,
                redacted_fields=redacted_fields,
                prompt_severities=merged_prompt_sev,
                response_severities={},
                jailbreak_detected=prompt_verdict.jailbreak_detected,
                attachments=attachment_reports,
            ),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            quota=_quota_report(post_status),
            session_attachments=_session_snapshot(),
        )

    # --- Persist + record usage (skip persistence in legacy mode) ------------
    # IMPORTANT: persist the *redacted* user content, not the raw input.
    # We want subsequent turns to send the same redacted history to the model
    # that the redaction pipeline produced this turn — otherwise PII masked
    # on turn 1 leaks back into the prompt on turn 2.
    if not legacy_mode and session_id is not None:
        await sessions.append_message(
            user_id=user.user_id,
            session_id=session_id,
            role="user",
            content=prompt_text,
            prompt_tokens_delta=prompt_tokens or 0,
        )
        await sessions.append_message(
            user_id=user.user_id,
            session_id=session_id,
            role="assistant",
            content=final_reply,
            completion_tokens_delta=completion_tokens or 0,
        )

    await usage.record(user.user_id, prompt_tokens or 0, completion_tokens or 0)
    # Fetch the post-record status so the response shows up-to-date numbers.
    post_status = await usage.check(user.user_id)

    _audit(
        audit=audit,
        model=model, blocked_by=blocked_by, reason=audit_reason,
        backend=llm_backend,
        redacted_fields=redacted_fields, jailbreak=prompt_verdict.jailbreak_detected,
        prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
        attachment_count=len(req.attachments), attachment_bytes=attachment_bytes,
        session_attachment_count=sess_att_count,
        session_attachment_bytes_in_prompt=sess_att_bytes_prompt,
        session_attachment_evicted_count=sess_att_evicted,
        prompt_text=prompt_text,
        response_text=reply,
        user=user, session_id=session_id,
        usage_status=post_status,
    )

    return ChatResponse(
        reply=final_reply,
        model_id=model.id,
        session_id=session_id,
        guardrails=GuardrailReport(
            prompt_blocked=False,
            response_blocked=response_verdict.blocked,
            block_reason=audit_reason,
            redacted_fields=redacted_fields,
            prompt_severities=merged_prompt_sev,
            response_severities=response_verdict.severities,
            jailbreak_detected=prompt_verdict.jailbreak_detected,
            attachments=attachment_reports,
        ),
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        quota=_quota_report(post_status),
        session_attachments=_session_snapshot(),
    )
