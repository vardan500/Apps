"""Service seam (Protocols) the workflow depends on.

The workflow never imports ``api-py`` or any concrete SDK — it depends only on
these Protocols. This is what lets the *same* ``Workflow`` run in two runtimes:

* **In-process (api-py):** inject adapters over the existing live singletons —
  ``PiiScrubber`` (``services/language_pii.py``), ``ContentSafetyGuard``
  (``services/content_safety.py``), and ``FoundryAgentProvider``
  (``services/llm/control_plane.py``). Those classes already satisfy these
  shapes (a thin :class:`ModelRouter` adapter maps ``complete(model, messages)``
  to ``complete(model_id, turns)``).
* **Hosted Foundry (later):** provide concrete implementations built from env.

``SafetyVerdict`` is structural: api-py's ``services.content_safety.GuardVerdict``
already exposes exactly these attributes, so it can be returned as-is.
"""

from __future__ import annotations

from typing import Optional, Protocol, runtime_checkable

from .contract import ChatTurn, ModelReply


@runtime_checkable
class Redactor(Protocol):
    """Two-layer PII redaction (regex + ML/NER), fail-closed."""

    async def redact(self, text: str) -> tuple[str, list[str]]:
        """Return ``(redacted_text, hit_labels)``."""
        ...


class SafetyVerdict(Protocol):
    """Structural shape of a Content Safety verdict (api-py's ``GuardVerdict``)."""

    blocked: bool
    reason: Optional[str]
    severities: dict[str, int]
    jailbreak_detected: bool


@runtime_checkable
class SafetyGuard(Protocol):
    """Azure Content Safety + Prompt Shields, two-sided."""

    async def inspect_prompt(
        self, text: str, documents: Optional[list[str]] = None
    ) -> SafetyVerdict: ...

    async def inspect_response(self, text: str) -> SafetyVerdict: ...


@runtime_checkable
class ModelRouter(Protocol):
    """Routes a ``model_id`` to its per-model Foundry agent and completes."""

    async def complete(self, model_id: str, turns: list[ChatTurn]) -> ModelReply:
        """Run the model. Raise
        :class:`~guardrail_workflow.errors.ContentFilterBlocked` for a Foundry
        content-filter rejection; let any other transport error propagate.
        """
        ...


@runtime_checkable
class RefusalDetector(Protocol):
    """Detects a model refusal (Anthropic sentinel) in a reply."""

    def parse(self, reply: str, provider: str) -> Optional[str]:
        """Return a user-facing block message if ``reply`` is a refusal, else None."""
        ...
