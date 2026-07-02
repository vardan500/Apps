"""LLM provider seam + Foundry control-plane backend.

See ``base.py`` for the ``LLMProvider`` Protocol / ``LLMResult`` and
``factory.py`` for ``build_llm_provider`` (used by ``main.py``). The single
backend is the Foundry control plane (a service-managed Foundry agent per
deployed model via the Microsoft Agent Framework) in ``control_plane.py``.
"""

from services.llm.base import (
    BACKEND_CONTROL_PLANE,
    LLMProvider,
    LLMResult,
)
from services.llm.factory import build_llm_provider

__all__ = [
    "BACKEND_CONTROL_PLANE",
    "LLMProvider",
    "LLMResult",
    "build_llm_provider",
]
