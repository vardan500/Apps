# guardrail-workflow

The AIConcierge guardrail pipeline packaged as a **Microsoft Agent Framework**
`Workflow`. One definition, two runtimes:

| Runtime | Who runs it | How | Status |
|---|---|---|---|
| **A — in-process** | `api-py` `POST /api/workflow-chat` | injects its live `PiiScrubber` / `ContentSafetyGuard` / `FoundryAgentProvider` singletons and runs the workflow in-process | **implemented** |
| **B — hosted Foundry** | a hosted Foundry agent | `hosted/main.py` builds concrete services from env and serves the `invocations` protocol | **scaffold only** (deploy later) |

## Pipeline

```
Redact (regex + Azure Language PII)
  → InputSafety (Content Safety analyze_text + Prompt Shields)   ── blocked? ─┐
  → Route (modelId → per-model Foundry agent)  ── content-filter? ─┐          │
  → OutputSafety (Anthropic-refusal + Content Safety on reply)     │          │
  → GuardrailResult  ◀────────────────────────────────────────────┴──────────┘
```

A block sets `state.blocked`; downstream stages no-op, so short-circuiting needs
no conditional edges. `block_stage` mirrors api-py's audit `blocked_by` taxonomy.

## Service seam (why it's standalone)

The workflow depends only on the Protocols in `guardrail_workflow/ports.py`
(`Redactor`, `SafetyGuard`, `ModelRouter`, `RefusalDetector`) — never on
`api-py`. In-process, api-py's existing classes satisfy those shapes directly
(a thin `ModelRouter` adapter maps `complete(model, messages)` →
`complete(model_id, turns)`).

## Use in-process

```python
from guardrail_workflow import build_guardrail_workflow, run_in_process, GuardrailRequest

workflow = build_guardrail_workflow(redactor=..., guard=..., router=...)
result = await run_in_process(workflow, GuardrailRequest(model_id="gpt-4o", prompt="hi"))
```

## Install

```bash
pip install -e .            # core (Runtime A). Add --pre if the framework is preview-only.
pip install -e ".[hosted]"  # + concrete impls for the hosted container (Runtime B)
pip install -e ".[test]"    # + pytest
```

## Code-sharing note (Runtime B)

In-process reuses api-py's live services — **no duplication**. The hosted
container can't import `api-py`, so `hosted/impl/` needs concrete port
implementations. When you actually deploy Runtime B, extract the three guardrail
service modules (`content_safety.py`, `language_pii.py`, `pii_redactor.py`) into
a shared library that both `api-py/services/` and `hosted/impl/` import — a
mechanical import redirect, no logic change. Until then `hosted/impl/` holds
thin stubs with TODOs.

## Deploy Runtime B

See `hosted/` and follow the `microsoft-foundry` skill's create-hosted flow
(`azd ai agent init --src ./hosted --deploy-mode code --runtime python_3_13
--entry-point main.py --project-id <existing Foundry project>`).
