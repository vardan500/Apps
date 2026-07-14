"""Hosted Foundry agent entry point (Runtime B) — serves the guardrail workflow.

Exposes the workflow over HTTP as the `invocations` protocol (bytes-in/bytes-out
JSON: :class:`GuardrailRequest` -> :class:`GuardrailResult`). This file is the
scaffold; when you deploy, run ``azd ai agent init`` in this folder to generate
the canonical ``azure.yaml`` service block and reconcile the entry point.

Deploy note: the container must be able to ``import guardrail_workflow``. Deploy
the whole ``guardrail-workflow`` package folder (with ``--entry-point
hosted/main.py``) — the ``sys.path`` shim below adds the package root so the
import resolves. The concrete redactor/safety services are deferred (see
``impl/redactor.py`` / ``impl/safety.py``); building the workflow raises until
the shared extraction is done.
"""

from __future__ import annotations

import os
import sys

# Make the package root importable so `import guardrail_workflow` resolves when
# the whole package folder is deployed with entry-point hosted/main.py.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi import FastAPI  # noqa: E402
from contextlib import asynccontextmanager  # noqa: E402

from guardrail_workflow import (  # noqa: E402
    GuardrailRequest,
    GuardrailResult,
    build_guardrail_workflow,
    run_in_process,
)

from impl.config import load_config  # noqa: E402
from impl.redactor import build_redactor  # noqa: E402
from impl.routing import FoundryModelRouter  # noqa: E402
from impl.safety import build_safety_guard  # noqa: E402


def build_workflow():
    cfg = load_config()
    return build_guardrail_workflow(
        redactor=build_redactor(cfg),      # deferred stub — raises until wired
        guard=build_safety_guard(cfg),     # deferred stub — raises until wired
        router=FoundryModelRouter(cfg),
        refusal=None,
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.workflow = build_workflow()
    yield


app = FastAPI(title="Guardrail Workflow Agent", lifespan=lifespan)


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/", response_model=GuardrailResult)
async def invoke(request: GuardrailRequest) -> GuardrailResult:
    """Invocations protocol handler: run the guardrail workflow once."""
    return await run_in_process(app.state.workflow, request)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8088")))
