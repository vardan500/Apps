"""Tests for the Foundry control-plane LLM provider (FoundryAgentProvider).

Model calls go through a service-managed Foundry agent per deployed model via the
Microsoft Agent Framework. These tests exercise the provider's message conversion,
result/usage mapping, per-model routing, and error normalization without a live
service (the FoundryAgent is faked).

Run with: python -m pytest tests/ (requires pytest + agent-framework-foundry).
Async code is driven via asyncio.run so no pytest-asyncio plugin is needed.
"""
from __future__ import annotations

import asyncio

import pytest

# The provider imports agent-framework-foundry at module load; skip the whole
# module cleanly if it isn't installed in this environment.
pytest.importorskip("agent_framework.foundry")

from azure.core.exceptions import HttpResponseError  # noqa: E402

from schemas import ChatMessage, ModelInfo  # noqa: E402
from services.llm import control_plane  # noqa: E402
from services.llm.base import BACKEND_CONTROL_PLANE, LLMResult  # noqa: E402
from services.llm.control_plane import (  # noqa: E402
    FoundryAgentProvider,
    _normalize_error,
    _status_of,
    _to_agent_messages,
)


def _run(coro):
    return asyncio.run(coro)


def _role(msg) -> str:
    return getattr(msg.role, "value", None) or str(msg.role)


_MODEL = ModelInfo(
    id="gpt", display_name="GPT", deployment_name="gpt-4o", agent_name="tcai-gpt"
)


class _FakeResponse:
    def __init__(self, text, usage=None):
        self.text = text
        self.usage_details = usage


class _FakeAgent:
    def __init__(self, response=None, exc=None):
        self._response = response
        self._exc = exc
        self.calls = []
        self.closed = False

    async def run(self, messages):
        self.calls.append(messages)
        if self._exc is not None:
            raise self._exc
        return self._response

    async def close(self):
        self.closed = True


class _FakeHttpError(HttpResponseError):
    """HttpResponseError without the heavy __init__, keeping isinstance identity."""

    def __init__(self, status_code, message="boom"):
        self.status_code = status_code
        self.message = message
        self.error = None


class _FakeOpenAIError(Exception):
    """A non-azure-core service error (e.g. an openai-style 400)."""

    def __init__(self, status_code, message):
        super().__init__(message)
        self.status_code = status_code


def _provider_with_agents(agents):
    p = FoundryAgentProvider.__new__(FoundryAgentProvider)  # bypass real FoundryAgent
    p._agents = agents
    p._endpoint = "https://x.services.ai.azure.com/api/projects/p"
    p._credential = None
    return p


# --- _to_agent_messages ------------------------------------------------------


def test_to_agent_messages_drops_system_and_maps_roles():
    msgs = [
        ChatMessage(role="system", content="rules"),
        ChatMessage(role="user", content="hi"),
        ChatMessage(role="assistant", content="hello"),
        ChatMessage(role="tool", content="unknown-role"),
    ]
    out = _to_agent_messages(msgs)

    # system dropped; user/assistant kept; unknown role -> user
    assert [_role(m) for m in out] == ["user", "assistant", "user"]
    assert [m.text for m in out] == ["hi", "hello", "unknown-role"]


# --- complete: result + usage mapping + routing ------------------------------


def test_complete_maps_text_and_usage():
    # UsageDetails is a dict subclass in the SDK — counts are keys.
    usage = {"input_token_count": 3, "output_token_count": 4}
    agent = _FakeAgent(_FakeResponse("the reply", usage))
    provider = _provider_with_agents({"gpt": agent})

    result = _run(provider.complete(_MODEL, [ChatMessage(role="user", content="q")]))

    assert result == LLMResult("the reply", 3, 4, BACKEND_CONTROL_PLANE)
    assert agent.calls  # the agent was actually invoked


def test_complete_handles_missing_usage():
    agent = _FakeAgent(_FakeResponse("hi", usage=None))
    provider = _provider_with_agents({"gpt": agent})

    result = _run(provider.complete(_MODEL, []))

    assert result.reply == "hi"
    assert result.prompt_tokens is None
    assert result.completion_tokens is None


def test_complete_routes_by_model_id_case_insensitive():
    right = _FakeAgent(_FakeResponse("right"))
    wrong = _FakeAgent(_FakeResponse("wrong"))
    provider = _provider_with_agents({"gpt": right, "other": wrong})

    model = ModelInfo(
        id="GPT", display_name="GPT", deployment_name="gpt-4o", agent_name="tcai-gpt"
    )
    result = _run(provider.complete(model, []))

    assert result.reply == "right"
    assert wrong.calls == []


def test_complete_unknown_model_raises():
    provider = _provider_with_agents({})
    with pytest.raises(ValueError):
        _run(provider.complete(_MODEL, []))


def test_complete_normalizes_run_failure_to_http_error():
    # A non-azure-core error from agent.run is normalized so main.py's
    # `except HttpResponseError` still handles it (502 / content-filter path).
    agent = _FakeAgent(exc=_FakeOpenAIError(400, "content filter triggered"))
    provider = _provider_with_agents({"gpt": agent})

    with pytest.raises(HttpResponseError) as ei:
        _run(provider.complete(_MODEL, []))
    assert ei.value.status_code == 400


# --- error normalization -----------------------------------------------------


def test_normalize_error_passthrough_http_error():
    err = _FakeHttpError(400)
    assert _normalize_error(err) is err


def test_normalize_error_unwraps_from_cause_chain():
    inner = _FakeHttpError(503)
    try:
        raise ValueError("wrapper") from inner
    except ValueError as ex:
        assert _normalize_error(ex) is inner


def test_normalize_error_wraps_generic_and_preserves_status_and_message():
    norm = _normalize_error(_FakeOpenAIError(400, "content filter triggered"))
    assert isinstance(norm, HttpResponseError)
    assert norm.status_code == 400
    # message is carried on .error so _content_filter_detail can classify it
    assert norm.error.message == "content filter triggered"


def test_normalize_error_without_status_yields_no_status():
    norm = _normalize_error(ValueError("nope"))
    assert isinstance(norm, HttpResponseError)
    assert _status_of(norm) is None


# --- _status_of --------------------------------------------------------------


@pytest.mark.parametrize(
    "exc, expected",
    [
        (_FakeOpenAIError(400, "x"), 400),
        (_FakeHttpError(503), 503),
        (ValueError("nope"), None),
    ],
)
def test_status_of(exc, expected):
    assert _status_of(exc) == expected


# --- aclose ------------------------------------------------------------------


def test_aclose_closes_all_agents():
    a, b = _FakeAgent(), _FakeAgent()
    provider = _provider_with_agents({"gpt": a, "other": b})

    _run(provider.aclose())

    assert a.closed and b.closed


# --- __init__ ----------------------------------------------------------------


def test_init_requires_project_endpoint():
    from types import SimpleNamespace

    settings = SimpleNamespace(foundry_project_endpoint="", foundry_models=[])
    with pytest.raises(ValueError):
        FoundryAgentProvider(settings, credential=None)


def test_init_builds_one_agent_per_model(monkeypatch):
    from types import SimpleNamespace

    from config import ModelInfoConfig

    built = []

    def _fake_agent_ctor(**kwargs):
        built.append(kwargs)
        return _FakeAgent()

    monkeypatch.setattr(control_plane, "FoundryAgent", _fake_agent_ctor)

    settings = SimpleNamespace(
        foundry_project_endpoint="https://x.services.ai.azure.com/api/projects/p",
        foundry_models=[
            ModelInfoConfig(
                id="gpt", display_name="GPT", deployment_name="gpt-4o",
                agent_name="tcai-gpt",
            ),
            ModelInfoConfig(
                id="claude", display_name="Claude", deployment_name="claude-x",
                agent_name="tcai-claude", agent_version="2", provider="anthropic",
            ),
        ],
    )
    provider = FoundryAgentProvider(settings, credential=object())

    assert set(provider._agents) == {"gpt", "claude"}
    # agent_version is only passed when set
    assert "agent_version" not in built[0]
    assert built[1]["agent_version"] == "2"
    assert [b["agent_name"] for b in built] == ["tcai-gpt", "tcai-claude"]
