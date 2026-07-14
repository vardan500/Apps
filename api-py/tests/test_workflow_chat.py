"""Integration tests for POST /api/workflow-chat (Runtime A).

Builds a minimal FastAPI app that mounts only ``workflow_chat_router`` with a
*real* in-process guardrail workflow (built from fake redactor/guard + the real
``CatalogModelRouter`` over a fake control-plane provider) and fake session /
usage / audit stores. This exercises the whole additive path: model lookup,
session create, quota gate, workflow execution, persistence of the *redacted*
prompt, usage recording, audit, and response mapping.

Async is driven by Starlette's TestClient; no pytest-asyncio plugin needed
(matches the api-py/tests convention).
"""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from auth import UserContext, get_current_user
from config import ModelInfoConfig
from routes.workflow_chat import router as workflow_chat_router
from services.llm.base import LLMResult
from services.llm.workflow_router import CatalogModelRouter
from services.model_catalog import ModelCatalog

from guardrail_workflow import build_guardrail_workflow


# --- fakes for the injected guardrail services ------------------------------


@dataclass
class _Verdict:
    blocked: bool = False
    reason: str | None = None
    severities: dict | None = None
    jailbreak_detected: bool = False

    def __post_init__(self):
        if self.severities is None:
            self.severities = {}


class FakeRedactor:
    async def redact(self, text: str):
        if "123-45-6789" in text:
            return text.replace("123-45-6789", "[REDACTED_SSN]"), ["SSN"]
        return text, []


class FakeGuard:
    def __init__(self, *, block_prompt=False, block_response=False):
        self._bp = block_prompt
        self._br = block_response

    async def inspect_prompt(self, text, documents=None):
        if self._bp:
            return _Verdict(blocked=True, reason="Category Hate severity 6", severities={"Hate": 6})
        return _Verdict(severities={"Hate": 0})

    async def inspect_response(self, text):
        if self._br:
            return _Verdict(blocked=True, reason="Response Violence 6", severities={"Violence": 6})
        return _Verdict(severities={"Violence": 0})


class FakeProvider:
    """Stands in for FoundryAgentProvider (LLMProvider)."""

    backend = "control_plane"

    def __init__(self, reply="Hi there", ptoks=10, ctoks=5):
        self._reply = reply
        self._ptoks = ptoks
        self._ctoks = ctoks
        self.seen_messages = None

    async def complete(self, model, messages):
        self.seen_messages = messages
        return LLMResult(self._reply, self._ptoks, self._ctoks, self.backend)

    async def aclose(self):
        pass


# --- fake app-state stores --------------------------------------------------


class FakeSessions:
    def __init__(self):
        self.appended: list[dict] = []
        self._sessions: dict[str, SimpleNamespace] = {}
        self._counter = 0

    async def get_session(self, user_id, session_id):
        from services.storage import SessionNotFound

        if session_id not in self._sessions:
            raise SessionNotFound()
        return self._sessions[session_id]

    async def create_session(self, user_id, model_id):
        self._counter += 1
        sid = f"sess-{self._counter}"
        s = SimpleNamespace(id=sid, turn_count=0, model_id=model_id)
        self._sessions[sid] = s
        return s

    async def load_messages(self, user_id, session_id, limit_last_turns):
        return []

    async def append_message(self, **kwargs):
        self.appended.append(kwargs)


def _window(used=0, cap=1000, warn=False, blocked=False):
    return SimpleNamespace(used=used, cap=cap, warn=warn, blocked=blocked)


class FakeUsage:
    def __init__(self, blocked=False):
        self._blocked = blocked
        self.recorded: list[tuple[int, int]] = []

    async def check(self, user_id):
        return SimpleNamespace(
            daily=_window(blocked=self._blocked),
            monthly=_window(),
            warning=False,
            blocked=self._blocked,
        )

    async def record(self, user_id, p, c):
        self.recorded.append((p, c))


class FakeAudit:
    def __init__(self):
        self.chats: list[dict] = []
        self.events: list[dict] = []

    def log_chat(self, **kwargs):
        self.chats.append(kwargs)

    def log_session_event(self, **kwargs):
        self.events.append(kwargs)


# --- harness ----------------------------------------------------------------


def _build_client(*, guard=None, provider=None, usage=None, sessions=None):
    provider = provider or FakeProvider()
    catalog = ModelCatalog(
        [
            ModelInfoConfig(id="gpt-4o", displayName="GPT-4o", deploymentName="gpt-4o", agentName="tcai-gpt-4o"),
        ]
    )
    router = CatalogModelRouter(provider, catalog, lambda ex: None)
    workflow = build_guardrail_workflow(
        redactor=FakeRedactor(),
        guard=guard or FakeGuard(),
        router=router,
    )

    app = FastAPI()
    app.include_router(workflow_chat_router)
    app.state.settings = SimpleNamespace(
        workflow_chat_enabled=True,
        session_max_turns=50,
        session_context_max_turns=20,
    )
    app.state.catalog = catalog
    app.state.stores = SimpleNamespace(sessions=sessions or FakeSessions())
    app.state.usage = usage or FakeUsage()
    app.state.audit = FakeAudit()
    app.state.foundry = provider
    app.state.guardrail_workflow = workflow

    app.dependency_overrides[get_current_user] = lambda: UserContext(
        user_id="u1", object_id="o1", display_name="Test"
    )
    return app, TestClient(app), provider


def test_benign_creates_session_and_persists_reply():
    app, client, provider = _build_client()
    resp = client.post("/api/workflow-chat", json={"modelId": "gpt-4o", "message": {"role": "user", "content": "hello"}})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["reply"] == "Hi there"
    assert body["sessionId"] == "sess-1"
    assert body["guardrails"]["promptBlocked"] is False
    assert body["guardrails"]["responseBlocked"] is False
    assert body["promptTokens"] == 10 and body["completionTokens"] == 5
    assert body["quota"]["daily"]["cap"] == 1000
    # persisted both turns, usage recorded
    sessions = app.state.stores.sessions
    assert len(sessions.appended) == 2
    assert sessions.appended[0]["role"] == "user" and sessions.appended[1]["role"] == "assistant"
    assert app.state.usage.recorded == [(10, 5)]
    assert app.state.audit.chats[-1]["blocked_by"] == "none"


def test_pii_is_redacted_before_model_and_persistence():
    app, client, provider = _build_client()
    resp = client.post(
        "/api/workflow-chat",
        json={"modelId": "gpt-4o", "message": {"role": "user", "content": "my ssn is 123-45-6789"}},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["guardrails"]["redactedFields"] == ["SSN"]
    # model saw redacted prompt
    assert "[REDACTED_SSN]" in provider.seen_messages[-1].content
    assert "123-45-6789" not in provider.seen_messages[-1].content
    # persisted user turn is redacted, not raw
    user_turn = app.state.stores.sessions.appended[0]
    assert "[REDACTED_SSN]" in user_turn["content"]
    assert "123-45-6789" not in user_turn["content"]


def test_prompt_safety_block_does_not_persist_or_call_model():
    provider = FakeProvider()
    app, client, provider = _build_client(guard=FakeGuard(block_prompt=True), provider=provider)
    resp = client.post("/api/workflow-chat", json={"modelId": "gpt-4o", "message": {"role": "user", "content": "bad"}})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["guardrails"]["promptBlocked"] is True
    assert body["guardrails"]["responseBlocked"] is False
    assert body["reply"] == "Your message was blocked by content safety policy."
    assert provider.seen_messages is None  # model never called
    assert app.state.stores.sessions.appended == []  # turn dropped
    assert app.state.audit.chats[-1]["blocked_by"] == "content_safety:prompt"


def test_response_safety_block_persists_block_reply():
    app, client, provider = _build_client(guard=FakeGuard(block_response=True), provider=FakeProvider(reply="nasty"))
    resp = client.post("/api/workflow-chat", json={"modelId": "gpt-4o", "message": {"role": "user", "content": "hi"}})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["guardrails"]["responseBlocked"] is True
    assert body["reply"] == "The model's response was blocked by content safety policy."
    # response-safety block still persists (redacted prompt + block reply)
    assert len(app.state.stores.sessions.appended) == 2
    assert app.state.audit.chats[-1]["blocked_by"] == "content_safety:response"


def test_quota_block_returns_429():
    app, client, provider = _build_client(usage=FakeUsage(blocked=True))
    resp = client.post("/api/workflow-chat", json={"modelId": "gpt-4o", "message": {"role": "user", "content": "hi"}})
    assert resp.status_code == 429, resp.text
    assert "quota" in resp.json()["detail"]


def test_unknown_model_returns_400():
    app, client, provider = _build_client()
    resp = client.post("/api/workflow-chat", json={"modelId": "nope", "message": {"role": "user", "content": "hi"}})
    assert resp.status_code == 400


def test_attachments_rejected():
    app, client, provider = _build_client()
    resp = client.post(
        "/api/workflow-chat",
        json={
            "modelId": "gpt-4o",
            "message": {"role": "user", "content": "hi"},
            "attachments": [{"name": "f.txt", "sizeBytes": 3, "content": "abc"}],
        },
    )
    assert resp.status_code == 400
