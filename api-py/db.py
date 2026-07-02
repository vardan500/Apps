"""Async SQLAlchemy engine + session factory.

The same code runs on SQLite (dev) and Azure Database for PostgreSQL
Flexible Server (prod). The only switch is ``settings.database_url``;
everything else — including the upsert helper below — is dialect-aware
at runtime, not at import time.

Flexible Server specifics handled here:
  * TLS is required by the service; we always pass an SSL context to
    asyncpg unless explicitly disabled via ``database_ssl=false``.
  * Three Postgres auth modes, selected by ``database_auth_mode``:
      - ``password``: classic native auth; credentials live in
        ``database_url``. No AAD calls.
      - ``entra``: passwordless Microsoft Entra ID auth. A fresh AAD
        access token is acquired via :class:`DefaultAzureCredential` on
        every new DBAPI connection and injected as the asyncpg password.
        The user in the URL must be the AAD principal name (managed
        identity, group, or user) configured on the server.
      - ``mixed``: matches Flexible Server's "PostgreSQL and Microsoft
        Entra authentication" server mode. We choose per-connection:
        if the URL (or connect arg) carries a non-empty password we use
        it as-is; otherwise we inject an AAD token. This lets one app
        instance talk to a server hosting both native and AAD roles
        without redeploying.
"""
from __future__ import annotations

import logging
import os
import ssl
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse

from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from config import Settings

logger = logging.getLogger(__name__)

# Auth modes accepted by ``Settings.database_auth_mode``. Kept here so the
# config layer and the engine layer agree on the spelling.
AUTH_MODE_PASSWORD = "password"
AUTH_MODE_ENTRA = "entra"
AUTH_MODE_MIXED = "mixed"
_VALID_AUTH_MODES = {AUTH_MODE_PASSWORD, AUTH_MODE_ENTRA, AUTH_MODE_MIXED}


def _ensure_sqlite_dir(database_url: str) -> None:
    """For local SQLite, make sure the parent directory exists before the
    engine tries to open the file. No-op for non-sqlite URLs."""
    if not database_url.startswith("sqlite"):
        return
    # sqlite+aiosqlite:///./data/tcai.db  ->  ./data/tcai.db
    parsed = urlparse(database_url)
    raw_path = parsed.path
    if raw_path.startswith("/") and os.name == "nt":
        # SQLAlchemy's relative-path form is sqlite+aiosqlite:///relative.db
        # which urlparse turns into "/relative.db"; strip the leading slash.
        raw_path = raw_path.lstrip("/")
    db_path = Path(raw_path)
    if db_path.parent and not db_path.parent.exists():
        db_path.parent.mkdir(parents=True, exist_ok=True)


def _is_postgres_url(url: str) -> bool:
    return url.startswith("postgresql") or url.startswith("postgres")


def _build_ssl_context(settings: Settings) -> ssl.SSLContext | bool | None:
    """Build the SSL context handed to asyncpg.

    Azure Database for PostgreSQL Flexible Server enforces TLS. We default
    to a verified context using the system trust store (which includes the
    DigiCert Global Root CA that Azure presents). Operators can pin an
    explicit CA bundle via ``database_ssl_ca_file`` or disable TLS for a
    local Postgres container by setting ``database_ssl=false``.
    """
    if not settings.database_ssl:
        return None
    if settings.database_ssl_ca_file:
        ctx = ssl.create_default_context(cafile=settings.database_ssl_ca_file)
    else:
        ctx = ssl.create_default_context()
    # Flexible Server always presents a valid cert; keep verification on.
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def _resolve_auth_mode(settings: Settings) -> str:
    """Resolve the effective Postgres auth mode.

    Back-compat: the older boolean ``database_entra_auth_enabled=true``
    still implies pure ``entra`` mode. Explicit ``database_auth_mode``
    always wins. Unknown values fall back to ``password`` with a warning
    so a typo can't silently disable auth altogether.
    """
    mode = (settings.database_auth_mode or "").strip().lower()
    if mode in _VALID_AUTH_MODES:
        return mode
    if mode:
        logger.warning(
            "tcai.db: unknown database_auth_mode=%r; falling back to 'password'",
            settings.database_auth_mode,
        )
    if settings.database_entra_auth_enabled:
        return AUTH_MODE_ENTRA
    return AUTH_MODE_PASSWORD


def _url_has_password(database_url: str) -> bool:
    """True iff the URL embeds a non-empty password segment."""
    try:
        parsed = urlparse(database_url)
    except ValueError:
        return False
    return bool(parsed.password)


def _install_entra_token_provider(
    engine: AsyncEngine,
    settings: Settings,
    *,
    mode: str,
    url_has_password: bool,
) -> None:
    """Wire DefaultAzureCredential into asyncpg's per-connect password.

    SQLAlchemy emits ``do_connect`` synchronously right before the DBAPI
    connects, so we can mutate ``cparams['password']`` with a freshly
    acquired AAD access token. Each new pool connection therefore carries
    a valid token; pool_pre_ping + recycle keep stale connections from
    outliving the token's lifetime.

    In ``mixed`` mode the listener only injects a token when the connect
    params don't already carry a password — so an operator can flip
    individual connections (or roles, via separate URLs in the future)
    between native and AAD auth without code changes.
    """
    # Import lazily so dev environments without azure-identity (SQLite-only)
    # don't pay the import cost.
    from azure.identity import DefaultAzureCredential

    credential = DefaultAzureCredential()
    scope = settings.database_entra_scope
    force_token = mode == AUTH_MODE_ENTRA

    @event.listens_for(engine.sync_engine, "do_connect")
    def _inject_aad_token(dialect, conn_rec, cargs, cparams):  # pragma: no cover - exercised in prod
        if not force_token:
            # Mixed mode: respect any password already supplied (from the
            # URL or a programmatic connect arg) and only acquire a token
            # when there's nothing to authenticate with.
            existing = cparams.get("password")
            if existing:
                return
        token = credential.get_token(scope)
        cparams["password"] = token.token
        # Surface token rotation in logs at debug level only — never log the token itself.
        logger.debug(
            "tcai.db: injected AAD access token for Postgres connect "
            "(mode=%s, expires_on=%s)",
            mode,
            token.expires_on,
        )

    if mode == AUTH_MODE_MIXED and not url_has_password:
        logger.info(
            "tcai.db: Postgres mixed-auth engine — URL has no password, "
            "AAD token will be injected on every new connection"
        )
    elif mode == AUTH_MODE_MIXED:
        logger.info(
            "tcai.db: Postgres mixed-auth engine — URL password present, "
            "AAD token only used as a fallback when password is unset"
        )


def create_engine(settings: Settings) -> AsyncEngine:
    _ensure_sqlite_dir(settings.database_url)

    engine_kwargs: dict[str, Any] = {
        "echo": settings.database_echo,
        "future": True,
        "pool_pre_ping": True,
    }

    auth_mode = AUTH_MODE_PASSWORD
    url_has_password = False
    if _is_postgres_url(settings.database_url):
        auth_mode = _resolve_auth_mode(settings)
        url_has_password = _url_has_password(settings.database_url)
        if auth_mode == AUTH_MODE_ENTRA and url_has_password:
            logger.warning(
                "tcai.db: database_auth_mode='entra' but database_url contains a "
                "password; the password will be overwritten with an AAD token on "
                "each connect. Remove the password from the URL to silence this warning."
            )

        connect_args: dict[str, Any] = {}
        ssl_ctx = _build_ssl_context(settings)
        if ssl_ctx is not None:
            connect_args["ssl"] = ssl_ctx
        if connect_args:
            engine_kwargs["connect_args"] = connect_args
        # Recycle below the typical AAD token lifetime (~1h) so pooled
        # connections don't outlive their token when Entra auth is on, and
        # so Flexible Server's idle-connection limits don't surprise us.
        engine_kwargs["pool_recycle"] = settings.database_pool_recycle_seconds

    engine = create_async_engine(settings.database_url, **engine_kwargs)

    # WAL mode greatly improves reader/writer concurrency on SQLite. Harmless
    # to attempt; the listener no-ops on other dialects.
    if engine.dialect.name == "sqlite":
        @event.listens_for(engine.sync_engine, "connect")
        def _set_sqlite_pragma(dbapi_connection, _):  # pragma: no cover
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    if engine.dialect.name in ("postgresql", "postgres") and auth_mode in (
        AUTH_MODE_ENTRA,
        AUTH_MODE_MIXED,
    ):
        _install_entra_token_provider(
            engine,
            settings,
            mode=auth_mode,
            url_has_password=url_has_password,
        )
        logger.info(
            "tcai.db: Postgres engine configured with auth_mode=%s (scope=%s)",
            auth_mode,
            settings.database_entra_scope,
        )

    return engine


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


def upsert_stmt(
    table: Any,
    values: dict[str, Any],
    *,
    index_elements: Iterable[str],
    update_columns: Iterable[str],
    dialect_name: str,
):
    """Portable INSERT...ON CONFLICT helper.

    SQLAlchemy's dialect-specific ``insert(...).on_conflict_do_update(...)``
    is the same shape on SQLite and Postgres but is imported from different
    modules. Centralizing it here keeps store code free of dialect checks.
    """
    if dialect_name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as _insert
    elif dialect_name in ("postgresql", "postgres"):
        from sqlalchemy.dialects.postgresql import insert as _insert
    else:  # pragma: no cover - guard for unsupported backends
        raise RuntimeError(f"upsert_stmt: unsupported dialect '{dialect_name}'")

    stmt = _insert(table).values(**values)
    set_ = {col: getattr(stmt.excluded, col) for col in update_columns}
    return stmt.on_conflict_do_update(
        index_elements=list(index_elements),
        set_=set_,
    )
