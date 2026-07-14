"""Concrete ``ModelRouter`` for the hosted runtime.

Routes ``model_id`` to its per-model Foundry agent via the Microsoft Agent
Framework (``agent-framework-foundry``), keyless (Entra) only — the same
mechanism as api-py's ``services/llm/control_plane.py`` ``FoundryAgentProvider``.
The content-filter mapping mirrors api-py's ``_content_filter_detail``; unify
them in the shared extraction (see the package README) when Runtime B ships.
"""

from __future__ import annotations

from typing import Dict, Iterable, Optional

from agent_framework import Message as FrameworkMessage
from agent_framework.foundry import FoundryAgent
from azure.core.exceptions import HttpResponseError
from azure.identity.aio import DefaultAzureCredential

from guardrail_workflow import ChatTurn, ContentFilterBlocked, ModelReply

from .config import HostedConfig, ModelCfg

# Mirrors api-py/main.py _FOUNDRY_POLICY_CODES.
_FOUNDRY_POLICY_CODES = {
    "content_filter",
    "cyber_policy",
    "content_policy_violation",
    "responsible_ai_policy_violation",
    "jailbreak",
}


def _to_messages(turns: Iterable[ChatTurn]) -> list[FrameworkMessage]:
    out: list[FrameworkMessage] = []
    for t in turns:
        role = t.role.lower()
        if role == "system":
            continue
        if role not in ("user", "assistant"):
            role = "user"
        out.append(FrameworkMessage(role=role, contents=[t.content]))
    return out


def _content_filter_reply(ex: HttpResponseError) -> Optional[tuple[str, str]]:
    """Return ``(code, user_message)`` for a content-filter 400, else None.

    Compact port of api-py/main.py ``_content_filter_detail`` +
    ``content_filter_block_reply``.
    """
    status = getattr(ex, "status_code", None) or getattr(ex, "status", None)
    if status != 400:
        return None
    err = getattr(ex, "error", None)
    code = getattr(err, "code", None) if err is not None else None
    message = getattr(err, "message", None) if err is not None else None
    if not code:
        lowered = (message or str(ex) or "").lower()
        if any(tok in lowered for tok in ("content policy", "content filter", "responsible ai", "cybersecurity")):
            code = "content_filter"
        else:
            return None
    if code not in _FOUNDRY_POLICY_CODES:
        return None
    msg = message if isinstance(message, str) else None
    if msg:
        return code, f"Your message was blocked by the model's content filter ({code}): {msg}"
    return code, f"Your message was blocked by the model's content filter ({code})."


class FoundryModelRouter:
    """Concrete :class:`~guardrail_workflow.ports.ModelRouter`."""

    def __init__(self, cfg: HostedConfig, credential: Optional[DefaultAzureCredential] = None) -> None:
        if not cfg.project_endpoint:
            raise ValueError("FOUNDRY_PROJECT_ENDPOINT is required for the hosted model router")
        self._credential = credential or DefaultAzureCredential()
        self._provider_by_id: Dict[str, str] = {m.id.lower(): m.provider for m in cfg.models}
        self._agents: Dict[str, FoundryAgent] = {
            m.id.lower(): self._build_agent(cfg.project_endpoint, m) for m in cfg.models
        }

    def _build_agent(self, endpoint: str, m: ModelCfg) -> FoundryAgent:
        kwargs = dict(project_endpoint=endpoint, agent_name=m.agent_name, credential=self._credential)
        if m.agent_version:
            kwargs["agent_version"] = m.agent_version
        return FoundryAgent(**kwargs)

    async def complete(self, model_id: str, turns: list[ChatTurn]) -> ModelReply:
        key = model_id.lower()
        agent = self._agents.get(key)
        if agent is None:
            raise ValueError(f"No Foundry agent configured for model '{model_id}'")
        try:
            resp = await agent.run(_to_messages(turns))
        except HttpResponseError as ex:
            cf = _content_filter_reply(ex)
            if cf is not None:
                raise ContentFilterBlocked(cf[0], cf[1]) from ex
            raise

        usage = getattr(resp, "usage_details", None)
        return ModelReply(
            text=resp.text or "",
            provider=self._provider_by_id.get(key, "azure_openai"),
            prompt_tokens=_usage(usage, "input_token_count"),
            completion_tokens=_usage(usage, "output_token_count"),
        )


def _usage(usage: object, key: str) -> Optional[int]:
    if usage is None:
        return None
    if isinstance(usage, dict):
        return usage.get(key)
    return getattr(usage, key, None)
