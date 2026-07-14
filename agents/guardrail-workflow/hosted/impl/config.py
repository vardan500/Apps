"""Hosted-runtime configuration, loaded from environment variables.

The hosted Foundry agent gets the same values api-py uses, injected via the
agent service's ``environmentVariables`` in ``azure.yaml`` / the azd env.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field


@dataclass
class ModelCfg:
    id: str
    agent_name: str
    deployment_name: str
    provider: str = "azure_openai"
    agent_version: str | None = None


@dataclass
class HostedConfig:
    project_endpoint: str
    models: list[ModelCfg] = field(default_factory=list)
    content_safety_endpoint: str = ""
    content_safety_api_key: str | None = None
    content_safety_block_severity_threshold: int = 4
    language_endpoint: str = ""
    language_api_key: str | None = None
    language_pii_skip_categories: list[str] = field(default_factory=list)
    anthropic_refusal_regex_fallback: bool = False


def load_config() -> HostedConfig:
    raw_models = json.loads(os.getenv("FOUNDRY_MODELS", "[]"))
    models = [
        ModelCfg(
            id=m["id"],
            agent_name=m["agentName"],
            deployment_name=m.get("deploymentName", m["id"]),
            provider=m.get("provider", "azure_openai"),
            agent_version=m.get("agentVersion"),
        )
        for m in raw_models
    ]
    skip = os.getenv(
        "LANGUAGE_PII_SKIP_CATEGORIES",
        "Organization,PersonType,DateTime,Quantity,URL",
    )
    return HostedConfig(
        project_endpoint=os.getenv("FOUNDRY_PROJECT_ENDPOINT", ""),
        models=models,
        content_safety_endpoint=os.getenv("CONTENT_SAFETY_ENDPOINT", ""),
        content_safety_api_key=os.getenv("CONTENT_SAFETY_API_KEY") or None,
        content_safety_block_severity_threshold=int(
            os.getenv("CONTENT_SAFETY_BLOCK_SEVERITY_THRESHOLD", "4")
        ),
        language_endpoint=os.getenv("LANGUAGE_ENDPOINT", ""),
        language_api_key=os.getenv("LANGUAGE_API_KEY") or None,
        language_pii_skip_categories=[c for c in skip.split(",") if c.strip()],
        anthropic_refusal_regex_fallback=(
            os.getenv("ANTHROPIC_REFUSAL_REGEX_FALLBACK_ENABLED", "false").lower() == "true"
        ),
    )
