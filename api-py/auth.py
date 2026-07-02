"""Identity dependency.

Two modes, switched by config:

* ``auth_dev_header_enabled`` (local dev) — trust the ``X-User-Id`` request
  header. The web's dev login control sets this from the sidebar.
* ``auth_easy_auth_enabled`` (App Service prod) — trust the principal that
  App Service Easy Auth injects into ``X-MS-CLIENT-PRINCIPAL`` after it has
  already validated the Entra ID bearer token. We only need to base64-decode
  the JSON envelope and pull the UPN + ``oid`` claims out of it.

Downstream code only depends on ``UserContext.user_id``; ``object_id`` and
``display_name`` are additive and used by audit logging + the ``/api/me``
echo endpoint.
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

from fastapi import Header, HTTPException, Request
from fastapi.security import SecurityScopes

if TYPE_CHECKING:
    from fastapi_azure_auth import SingleTenantAzureAuthorizationCodeBearer


log = logging.getLogger("tcai.auth")


@dataclass(frozen=True)
class UserContext:
    user_id: str
    object_id: Optional[str] = None
    display_name: Optional[str] = None


# --- Entra JWT validation (fastapi-azure-auth) ------------------------------
# When auth_jwt_enabled is set, the SPA signs in with MSAL and forwards the
# access token directly; we validate it in-process (signature, issuer,
# audience, expiry) rather than trusting an upstream Easy Auth principal.
# The scheme is built + its OpenID config loaded once at startup by
# configure_jwt_auth(); validation errors surface in the app's own logs /
# Application Insights, which makes them debuggable (unlike Easy Auth).

_azure_scheme: "SingleTenantAzureAuthorizationCodeBearer | None" = None


async def configure_jwt_auth(settings) -> None:
    """Build the Entra bearer scheme and preload its OpenID metadata. Safe to
    call when JWT auth is disabled (it becomes a no-op)."""
    global _azure_scheme
    if not settings.auth_jwt_enabled:
        _azure_scheme = None
        return
    if not (settings.entra_tenant_id and settings.entra_api_client_id):
        raise RuntimeError(
            "auth_jwt_enabled=true requires ENTRA_TENANT_ID and "
            "ENTRA_API_CLIENT_ID to be set."
        )
    from fastapi_azure_auth import SingleTenantAzureAuthorizationCodeBearer

    scope = f"api://{settings.entra_api_client_id}/{settings.entra_api_scope}"
    _azure_scheme = SingleTenantAzureAuthorizationCodeBearer(
        app_client_id=settings.entra_api_client_id,
        tenant_id=settings.entra_tenant_id,
        scopes={scope: settings.entra_api_scope},
        auto_error=False,
    )
    await _azure_scheme.openid_config.load_config()
    log.info("Entra JWT validation enabled (audience=%s).", settings.entra_api_client_id)


_JWT_UPN_FIELDS = ("preferred_username", "upn", "email")


async def _resolve_from_jwt(request: Request) -> UserContext:
    if _azure_scheme is None:
        raise HTTPException(status_code=500, detail="JWT auth not configured")
    user = await _azure_scheme(request=request, security_scopes=SecurityScopes())
    if user is None:
        raise HTTPException(status_code=401, detail="Missing or invalid bearer token")

    claims = getattr(user, "claims", {}) or {}
    upn = next(
        (claims.get(f) for f in _JWT_UPN_FIELDS if claims.get(f)),
        None,
    )
    oid = claims.get("oid") or getattr(user, "oid", None)
    name = claims.get("name") or getattr(user, "name", None)
    canonical = (upn or oid or "").strip().lower()
    if not canonical:
        raise HTTPException(status_code=401, detail="Token missing UPN/oid claim")
    return UserContext(user_id=canonical, object_id=oid, display_name=name or upn)


# --- Easy Auth principal parsing --------------------------------------------
# The header is base64(JSON) with shape:
#   {"auth_typ":"aad","name_typ":"...","role_typ":"...",
#    "claims":[{"typ":"<claim uri or short name>", "val":"..."}, ...]}
# We accept both v1 (long URIs) and v2 (short names) claim types so the
# parser is resilient to Easy Auth runtime upgrades.

_UPN_CLAIM_TYPES = {
    "preferred_username",
    "upn",
    "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/upn",
    "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress",
    "email",
}
_OID_CLAIM_TYPES = {
    "oid",
    "http://schemas.microsoft.com/identity/claims/objectidentifier",
}
_NAME_CLAIM_TYPES = {
    "name",
    "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/name",
}


def _decode_principal(raw: str) -> Optional[dict]:
    if not raw:
        return None
    try:
        decoded = base64.b64decode(raw, validate=False)
        return json.loads(decoded.decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeDecodeError) as exc:
        log.warning("Failed to decode X-MS-CLIENT-PRINCIPAL: %s", exc)
        return None


def _first_claim(principal: dict, claim_types: set[str]) -> Optional[str]:
    for claim in principal.get("claims") or []:
        typ = claim.get("typ")
        val = claim.get("val")
        if typ and val and typ in claim_types:
            return val
    return None


def _resolve_from_easy_auth(principal_header: Optional[str]) -> UserContext:
    if not principal_header:
        raise HTTPException(
            status_code=401,
            detail="Missing Easy Auth principal header",
        )
    principal = _decode_principal(principal_header)
    if not principal:
        raise HTTPException(status_code=401, detail="Invalid principal header")

    upn = _first_claim(principal, _UPN_CLAIM_TYPES)
    name = _first_claim(principal, _NAME_CLAIM_TYPES)
    oid = _first_claim(principal, _OID_CLAIM_TYPES)

    # UPN drives the canonical user_id. Fall back to oid only if UPN is
    # genuinely missing (some service principals) so we never end up with
    # an empty user_id silently.
    canonical = (upn or oid or "").strip().lower()
    if not canonical:
        raise HTTPException(
            status_code=401,
            detail="Principal missing UPN/oid claim",
        )

    return UserContext(
        user_id=canonical,
        object_id=oid,
        display_name=name or upn,
    )


async def get_current_user(
    request: Request,
    x_user_id: str | None = Header(default=None, alias="X-User-Id"),
) -> UserContext:
    settings = request.app.state.settings

    if settings.auth_jwt_enabled:
        return await _resolve_from_jwt(request)

    if settings.auth_easy_auth_enabled:
        principal_header = request.headers.get(settings.auth_easy_auth_header)
        return _resolve_from_easy_auth(principal_header)

    if settings.auth_dev_header_enabled:
        if not x_user_id or not x_user_id.strip():
            raise HTTPException(
                status_code=401,
                detail="Missing X-User-Id header (dev auth mode)",
            )
        return UserContext(user_id=x_user_id.strip())

    # No auth mode enabled — fail loud rather than silently serving
    # anonymous traffic. main.py also checks this at startup, but defend
    # in depth in case settings are mutated post-boot.
    raise HTTPException(
        status_code=401,
        detail="Authentication not configured",
    )
