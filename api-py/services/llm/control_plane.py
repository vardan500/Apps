"""Foundry control-plane LLM provider.

Model request/response calls go through a **service-managed Foundry agent per
deployed model** on the Foundry control plane, via the Microsoft Agent Framework
(``agent-framework-foundry``), async. Each model in ``FOUNDRY_MODELS`` names the
Foundry agent that backs it (``agentName`` / optional ``agentVersion``); the
agent's instructions, tools, and model live in Foundry (provisioned per model —
see ``scripts/provision_foundry_agents.py``).

This is the single implementation behind the :class:`~services.llm.base.LLMProvider`
seam. Keyless (Entra) only.

Note (version-sensitive, isolated to this module): the framework message class is
``agent_framework.Message`` (``Message(role=..., contents=[...])``); if a future
``agent-framework-foundry`` renames it, adjust the import and
:func:`_to_agent_messages` here. The response exposes ``.text`` and
``.usage_details`` (``agent_framework.UsageDetails`` with ``input_token_count`` /
``output_token_count``).
"""

from __future__ import annotations

import inspect
import logging
from types import SimpleNamespace
from typing import Dict, Iterable, List, Optional

from agent_framework import Message as FrameworkMessage
from agent_framework.foundry import FoundryAgent
from azure.core.exceptions import HttpResponseError
from azure.identity.aio import DefaultAzureCredential

from config import ModelInfoConfig, Settings
from schemas import ChatMessage, ModelInfo
from services.llm.base import BACKEND_CONTROL_PLANE, LLMResult

log = logging.getLogger(__name__)


def _to_agent_messages(messages: Iterable[ChatMessage]) -> List[FrameworkMessage]:
    """Convert pipeline messages to Agent Framework messages.

    ``system`` messages are dropped: a ``FoundryAgent``'s instructions live in
    its Foundry definition and the service strips client-sent system/developer
    messages anyway. Any role outside ``user``/``assistant`` is normalized to
    ``user`` (mirrors the former data-plane ``_to_sdk_messages`` behavior).
    """
    out: List[FrameworkMessage] = []
    for m in messages:
        role = m.role.lower()
        if role == "system":
            continue
        if role not in ("user", "assistant"):
            role = "user"
        out.append(FrameworkMessage(role=role, contents=[m.content]))
    return out


def _usage_count(usage: object, key: str) -> Optional[int]:
    """Read a token count from an Agent Framework ``UsageDetails``.

    ``UsageDetails`` is a ``dict`` subclass in current versions (counts are keys),
    but older/newer builds expose them as attributes — support both.
    """
    if usage is None:
        return None
    if isinstance(usage, dict):
        return usage.get(key)
    return getattr(usage, key, None)


def _status_of(ex: BaseException) -> Optional[int]:
    for attr in ("status_code", "status"):
        v = getattr(ex, attr, None)
        if isinstance(v, int):
            return v
    resp = getattr(ex, "response", None)
    v = getattr(resp, "status_code", None)
    return v if isinstance(v, int) else None


def _normalize_error(ex: BaseException) -> HttpResponseError:
    """Map an ``agent.run`` failure to an :class:`HttpResponseError`.

    The chat pipeline catches ``HttpResponseError`` and runs it through
    ``_content_filter_detail`` (a content-filter 400 becomes a friendly 200 block
    reply; anything else becomes a 502). We preserve that contract regardless of
    how the framework surfaces the error:

    * If an azure-core ``HttpResponseError`` is anywhere in the exception chain,
      return it unchanged — it already carries the Foundry error envelope.
    * Otherwise synthesize one, copying the status code and message so a
      detectable content-filter 400 still classifies as a block and everything
      else degrades to a 502.
    """
    cur: Optional[BaseException] = ex
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        if isinstance(cur, HttpResponseError):
            return cur
        seen.add(id(cur))
        cur = cur.__cause__ or cur.__context__

    wrapped = HttpResponseError(message=str(ex) or type(ex).__name__)
    status = _status_of(ex)
    if status is not None:
        wrapped.status_code = status
    # Give _content_filter_detail an envelope to inspect: with no explicit code it
    # falls back to token-matching the message, so a content-filter 400 is still
    # recognized.
    wrapped.error = SimpleNamespace(code=None, message=str(ex), innererror={})
    return wrapped


class FoundryAgentProvider:
    """Routes each model to its service-managed Foundry agent (control plane)."""

    backend = BACKEND_CONTROL_PLANE

    def __init__(self, settings: Settings, credential: Optional[DefaultAzureCredential]):
        if not settings.foundry_project_endpoint:
            raise ValueError(
                "FOUNDRY_PROJECT_ENDPOINT is required for the Foundry control plane"
            )
        if credential is None:
            # Control plane is keyless (Entra only) — no api-key shortcut.
            credential = DefaultAzureCredential()
        self._endpoint = settings.foundry_project_endpoint
        self._credential = credential
        # One FoundryAgent per deployed model, keyed by model id (lower-cased).
        self._agents: Dict[str, FoundryAgent] = {
            m.id.lower(): self._build_agent(m) for m in settings.foundry_models
        }

    def _build_agent(self, m: ModelInfoConfig) -> FoundryAgent:
        kwargs = dict(
            project_endpoint=self._endpoint,
            agent_name=m.agent_name,
            credential=self._credential,
        )
        if m.agent_version:
            kwargs["agent_version"] = m.agent_version
        return FoundryAgent(**kwargs)

    async def complete(
        self, model: ModelInfo, messages: Iterable[ChatMessage]
    ) -> LLMResult:
        agent = self._agents.get(model.id.lower())
        if agent is None:
            raise ValueError(f"No Foundry agent configured for model '{model.id}'")
        try:
            resp = await agent.run(_to_agent_messages(messages))
        except Exception as ex:  # noqa: BLE001 — normalize to the pipeline's contract
            raise _normalize_error(ex) from ex

        usage = getattr(resp, "usage_details", None)
        prompt_tokens = _usage_count(usage, "input_token_count")
        completion_tokens = _usage_count(usage, "output_token_count")
        return LLMResult(resp.text or "", prompt_tokens, completion_tokens, self.backend)

    async def aclose(self) -> None:
        for agent in self._agents.values():
            for meth in ("aclose", "close"):
                fn = getattr(agent, meth, None)
                if fn is None:
                    continue
                try:
                    res = fn()
                    if inspect.isawaitable(res):
                        await res
                except Exception:  # noqa: BLE001 — best-effort cleanup
                    log.debug("Error closing Foundry agent", exc_info=True)
                break
