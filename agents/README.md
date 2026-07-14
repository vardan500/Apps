# apps/agents

Agent workloads for AIConcierge, built on the Microsoft Agent Framework.

| Folder | What it is |
|---|---|
| [`guardrail-workflow/`](guardrail-workflow/README.md) | The guardrail pipeline (PII redaction → Content Safety + Prompt Shields → per-model Foundry routing → response Content Safety + Anthropic-refusal detection) as one Agent Framework `Workflow`. Runs **in-process** inside `api-py` (backs `POST /api/workflow-chat`) and ships with an **`azd ai agent` scaffold** to also deploy as a hosted Foundry agent. |

See each folder's README for details. New agents are added as sibling folders here.
