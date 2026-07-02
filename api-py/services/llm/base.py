"""LLM provider seam.

The chat pipeline talks to the model through this one interface instead of a
hardcoded SDK path. The single implementation is the Foundry **control plane**
(a service-managed Foundry agent per deployed model via the Microsoft Agent
Framework) — see ``services/llm/control_plane.py`` and the ``build_*`` factory
in ``services/llm/factory.py``. This mirrors the storage seam in
``services/storage`` (Protocols + a factory).
"""

from __future__ import annotations

from typing import Iterable, NamedTuple, Optional, Protocol

from schemas import ChatMessage, ModelInfo

# Backend label surfaced in audit/telemetry (queryable in KQL).
BACKEND_CONTROL_PLANE = "control_plane"


class LLMResult(NamedTuple):
    reply: str
    prompt_tokens: Optional[int]
    completion_tokens: Optional[int]
    # Access plane that served the call. Always "control_plane".
    backend: str


class LLMProvider(Protocol):
    """A model-completion backend behind the pipeline.

    Implementations must be safe to share across concurrent requests; the
    pipeline holds a single instance on ``app.state``.
    """

    # Label for the access plane this provider represents (one of the
    # ``BACKEND_*`` constants). Used by the fallback wrapper to build the
    # composite label and by the audit layer.
    backend: str

    async def complete(
        self, model: ModelInfo, messages: Iterable[ChatMessage]
    ) -> LLMResult: ...

    async def aclose(self) -> None: ...
