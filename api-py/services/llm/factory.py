"""LLM provider factory — mirrors ``services/storage.build_stores``.

Model calls go exclusively through the Foundry control plane: a service-managed
Foundry agent per deployed model, via the Microsoft Agent Framework. There is a
single implementation behind the seam.
"""

from __future__ import annotations

import logging
from typing import Optional

from azure.identity.aio import DefaultAzureCredential

from config import Settings
from services.llm.base import LLMProvider
from services.llm.control_plane import FoundryAgentProvider

log = logging.getLogger(__name__)


def build_llm_provider(
    settings: Settings, credential: Optional[DefaultAzureCredential]
) -> LLMProvider:
    log.info("LLM backend: control_plane (Foundry agent per deployed model)")
    return FoundryAgentProvider(settings, credential)
