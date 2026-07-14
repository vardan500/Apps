"""Assemble the guardrail pipeline as a Microsoft Agent Framework ``Workflow``.

One definition, two runtimes: ``api-py`` runs it in-process (injecting its live
guardrail singletons); the hosted Foundry agent runs the same object per
invocation. Build with injected ports, then :func:`run_in_process` for a single
call, or drive ``workflow.run(...)`` directly.
"""

from __future__ import annotations

from typing import Optional

from agent_framework import Workflow, WorkflowBuilder

from .contract import GuardrailRequest, GuardrailResult
from .executors import (
    InputSafetyExecutor,
    ModelRouterExecutor,
    OutputSafetyExecutor,
    RedactExecutor,
)
from .ports import ModelRouter, RefusalDetector, Redactor, SafetyGuard
from .refusal import SentinelRefusalDetector


def build_guardrail_workflow(
    *,
    redactor: Redactor,
    guard: SafetyGuard,
    router: ModelRouter,
    refusal: Optional[RefusalDetector] = None,
) -> Workflow:
    """Build the guardrail workflow from injected services.

    Stages (linear chain): Redact → InputSafety → Route → OutputSafety.
    A block short-circuits via ``state.blocked`` (downstream stages no-op).
    """
    refusal = refusal or SentinelRefusalDetector()

    redact = RedactExecutor(redactor)
    input_safety = InputSafetyExecutor(guard)
    model = ModelRouterExecutor(router)
    output_safety = OutputSafetyExecutor(guard, refusal)

    return (
        WorkflowBuilder(start_executor=redact, output_from=[output_safety])
        .add_edge(redact, input_safety)
        .add_edge(input_safety, model)
        .add_edge(model, output_safety)
        .build()
    )


async def run_in_process(workflow: Workflow, request: GuardrailRequest) -> GuardrailResult:
    """Run the workflow once and return its single :class:`GuardrailResult`."""
    result = await workflow.run(request)
    outputs = result.get_outputs()
    if not outputs:
        raise RuntimeError("Guardrail workflow produced no output")
    return outputs[0]
