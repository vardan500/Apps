"""Provision one service-managed Foundry agent per deployed model.

The app calls models exclusively through the Foundry control plane: each model in
``FOUNDRY_MODELS`` is backed by a Foundry agent (referenced by ``agentName`` /
optional ``agentVersion``). This script creates/updates those agents so their
server-side definition carries the same instructions the app used to send inline
(``Settings.composed_system_prompt`` — safety + formatting — plus the Anthropic
refusal directive for Claude models).

Run it at deploy time, and again whenever the system prompt changes
(``SYSTEM_PROMPT_SAFETY`` no longer takes effect at request time — it takes effect
here). Idempotent: ``create_version`` publishes a new version each run.

Usage (from the ``api-py`` directory, with the same env as the app):

    python scripts/provision_foundry_agents.py           # provision all models
    python scripts/provision_foundry_agents.py --dry-run # print, don't write

Requires ``azure-ai-projects>=2.2`` and Entra credentials with the "Azure AI User"
role on the Foundry project (``DefaultAzureCredential`` — e.g. ``az login`` or a
managed identity). ``FOUNDRY_PROJECT_ENDPOINT`` and ``FOUNDRY_MODELS`` must be set.
"""

from __future__ import annotations

import argparse
import os
import sys

# Make the api-py root importable regardless of the current working directory.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from azure.ai.projects import AIProjectClient  # noqa: E402
from azure.ai.projects.models import PromptAgentDefinition  # noqa: E402
from azure.identity import DefaultAzureCredential  # noqa: E402

from config import ModelInfoConfig, get_settings  # noqa: E402


def _instructions_for(settings, model: ModelInfoConfig) -> str:
    """Agent instructions = the same composed system prompt the app used to send,
    plus the Anthropic refusal contract for Claude models (so the refusal-sentinel
    behavior the pipeline still detects is honored server-side)."""
    parts = [settings.composed_system_prompt]
    if model.provider == "anthropic" and settings.anthropic_refusal_directive:
        parts.append(settings.anthropic_refusal_directive)
    return "\n\n".join(p for p in parts if p)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be provisioned without calling the service.",
    )
    args = parser.parse_args()

    settings = get_settings()
    if not settings.foundry_project_endpoint:
        print("ERROR: FOUNDRY_PROJECT_ENDPOINT is not set.", file=sys.stderr)
        return 2
    if not settings.foundry_models:
        print("ERROR: FOUNDRY_MODELS is empty — nothing to provision.", file=sys.stderr)
        return 2

    print(f"Foundry project: {settings.foundry_project_endpoint}")
    print(f"Models to provision: {len(settings.foundry_models)}")

    if args.dry_run:
        for m in settings.foundry_models:
            instructions = _instructions_for(settings, m)
            print(
                f"[dry-run] agent={m.agent_name!r} "
                f"version={m.agent_version or '(new)'} model={m.deployment_name!r} "
                f"instructions={len(instructions)} chars"
            )
        return 0

    credential = DefaultAzureCredential()
    with AIProjectClient(
        endpoint=settings.foundry_project_endpoint, credential=credential
    ) as project:
        for m in settings.foundry_models:
            instructions = _instructions_for(settings, m)
            agent = project.agents.create_version(
                agent_name=m.agent_name,
                definition=PromptAgentDefinition(
                    model=m.deployment_name,
                    instructions=instructions,
                ),
            )
            version = getattr(agent, "version", None) or getattr(agent, "agent_version", "?")
            print(
                f"provisioned agent={m.agent_name!r} version={version} "
                f"model={m.deployment_name!r} (model id={m.id!r})"
            )
    print("Done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
