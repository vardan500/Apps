"""Adapter: expose the Foundry control plane as the workflow's ``ModelRouter``.

The ``guardrail_workflow`` package routes on a bare ``model_id`` and a list of
``ChatTurn``; api-py routes on a ``ModelInfo`` + ``ChatMessage``. This shim maps
between them so the in-process workflow (Runtime A) reuses the existing
``FoundryAgentProvider`` and ``ModelCatalog`` unchanged.

Foundry content-filter rejections (surfaced as ``HttpResponseError``) are turned
into the workflow's ``ContentFilterBlocked`` using api-py's existing
``_content_filter_detail`` parser, injected at construction to avoid importing
``main`` (which would be circular).
"""

from __future__ import annotations

from typing import Callable, Optional

from azure.core.exceptions import HttpResponseError

from guardrail_workflow import ChatTurn, ContentFilterBlocked, ModelReply
from schemas import ChatMessage
from services.llm.base import LLMProvider
from services.model_catalog import ModelCatalog

# main._content_filter_detail returns an object with .code/.summary/.message.
ContentFilterDetailFn = Callable[[HttpResponseError], Optional[object]]


class CatalogModelRouter:
    """Concrete ``guardrail_workflow.ModelRouter`` over api-py's control plane."""

    def __init__(
        self,
        provider: LLMProvider,
        catalog: ModelCatalog,
        content_filter_detail: ContentFilterDetailFn,
    ) -> None:
        self._provider = provider
        self._catalog = catalog
        self._content_filter_detail = content_filter_detail

    async def complete(self, model_id: str, turns: list[ChatTurn]) -> ModelReply:
        model = self._catalog.get(model_id)
        if model is None:
            raise ValueError(f"Unknown model '{model_id}'")

        # The control plane drops client-sent system messages (instructions live
        # in the Foundry agent), so we forward only the user/assistant turns.
        messages = [ChatMessage(role=t.role, content=t.content) for t in turns]

        try:
            result = await self._provider.complete(model, messages)
        except HttpResponseError as ex:
            cf = self._content_filter_detail(ex)
            if cf is not None:
                code = getattr(cf, "code", "content_filter")
                message = getattr(cf, "message", None)
                summary = getattr(cf, "summary", code)
                user_message = (
                    f"Your message was blocked by the model's content filter ({code}): {message}"
                    if message
                    else f"Your message was blocked by the model's content filter ({code})."
                )
                raise ContentFilterBlocked(summary, user_message) from ex
            raise

        return ModelReply(
            text=result.reply,
            provider=model.provider,
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
        )
