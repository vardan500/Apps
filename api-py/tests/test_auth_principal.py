"""Tests for the Easy Auth principal parser in auth.py.

Run with: python -m pytest tests/ (requires pytest installed locally).
"""
from __future__ import annotations

import base64
import json

import pytest
from fastapi import HTTPException

from auth import _resolve_from_easy_auth


def _encode_principal(claims: list[dict]) -> str:
    payload = {
        "auth_typ": "aad",
        "name_typ": "name",
        "role_typ": "role",
        "claims": claims,
    }
    return base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")


def test_parses_upn_oid_and_name():
    header = _encode_principal([
        {"typ": "preferred_username", "val": "Alice.Smith@TCU.org"},
        {"typ": "oid", "val": "11111111-2222-3333-4444-555555555555"},
        {"typ": "name", "val": "Alice Smith"},
    ])
    user = _resolve_from_easy_auth(header)
    assert user.user_id == "alice.smith@tcu.org"
    assert user.object_id == "11111111-2222-3333-4444-555555555555"
    assert user.display_name == "Alice Smith"


def test_falls_back_to_oid_when_upn_missing():
    header = _encode_principal([
        {"typ": "oid", "val": "abc-oid"},
        {"typ": "name", "val": "Service Principal"},
    ])
    user = _resolve_from_easy_auth(header)
    assert user.user_id == "abc-oid"
    assert user.object_id == "abc-oid"


def test_supports_legacy_long_claim_uris():
    header = _encode_principal([
        {
            "typ": "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/upn",
            "val": "bob@tcu.org",
        },
        {
            "typ": "http://schemas.microsoft.com/identity/claims/objectidentifier",
            "val": "bob-oid",
        },
    ])
    user = _resolve_from_easy_auth(header)
    assert user.user_id == "bob@tcu.org"
    assert user.object_id == "bob-oid"


def test_missing_header_raises_401():
    with pytest.raises(HTTPException) as exc:
        _resolve_from_easy_auth(None)
    assert exc.value.status_code == 401


def test_garbage_header_raises_401():
    with pytest.raises(HTTPException) as exc:
        _resolve_from_easy_auth("not-base64!!!")
    assert exc.value.status_code == 401


def test_principal_without_identity_claims_raises_401():
    header = _encode_principal([{"typ": "tid", "val": "tenant"}])
    with pytest.raises(HTTPException) as exc:
        _resolve_from_easy_auth(header)
    assert exc.value.status_code == 401
