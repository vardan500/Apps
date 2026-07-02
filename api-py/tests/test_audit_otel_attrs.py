"""Tests for the App Insights customDimensions export contract in audit.py.

Each audit event must spread its fields onto the emitted ``LogRecord`` as
``audit_``-prefixed *scalar* attributes so the Azure Monitor OpenTelemetry
handler can export them as queryable ``customDimensions`` — while still carrying
the ``AuditEvent`` dataclass object the file/console formatters read.

Run with: python -m pytest tests/ (requires pytest installed locally).
"""
from __future__ import annotations

import logging

import pytest

from audit import AUDIT_LOGGER_NAME, AuditLogger


class _CapturingHandler(logging.Handler):
    """Records every LogRecord it receives for later inspection."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def captured_records():
    logger = logging.getLogger(AUDIT_LOGGER_NAME)
    handler = _CapturingHandler()
    logger.addHandler(handler)
    # Make sure the INFO records actually reach the handler regardless of how
    # the audit logger was configured by an earlier test / import.
    prev_level = logger.level
    logger.setLevel(logging.INFO)
    try:
        yield handler.records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(prev_level)


def _make_logger(*, appinsights_enabled: bool = True) -> AuditLogger:
    return AuditLogger(
        include_prompts=True,
        include_responses=True,
        max_text_chars=4000,
        appinsights_enabled=appinsights_enabled,
    )


def test_log_chat_spreads_scalar_audit_attributes(captured_records):
    _make_logger().log_chat(
        model_id="gpt-4.1",
        deployment_name="gpt-4.1",
        blocked_by="content_safety",
        reason="hate",
        redacted_fields=["email", "ssn"],
        jailbreak_detected=True,
        prompt_tokens=349,
        completion_tokens=10,
        prompt_text="Hi",
        response_text="Hello!",
        user="alice@tcu.org",
        session_id="abc123",
        turn_index=2,
        daily_used=359,
        daily_cap=100000,
    )

    assert len(captured_records) == 1
    record = captured_records[0]

    # The dataclass object is still present for the file/console formatters.
    assert hasattr(record, "audit_event")

    # Fields are spread as audit_-prefixed scalars for App Insights.
    assert record.audit_event_type == "chat"
    assert record.audit_user == "alice@tcu.org"
    assert record.audit_model_id == "gpt-4.1"
    assert record.audit_blocked_by == "content_safety"
    assert record.audit_jailbreak_detected is True
    assert record.audit_prompt_tokens == 349
    assert record.audit_completion_tokens == 10
    assert record.audit_turn_index == 2
    assert record.audit_prompt_text == "Hi"
    assert record.audit_response_text == "Hello!"
    # List field is coerced to a comma-joined string (OTel-scalar).
    assert record.audit_redacted_fields == "email,ssn"

    # Every exported value must be an OTel-acceptable scalar.
    for key, value in vars(record).items():
        if key.startswith("audit_") and key != "audit_event":
            assert isinstance(value, (str, int, float, bool)), (key, value)


def test_none_fields_are_omitted_not_exported(captured_records):
    _make_logger().log_chat(
        model_id="gpt-4.1",
        deployment_name="gpt-4.1",
        blocked_by="none",
        reason=None,  # should not appear as a customDimension
        redacted_fields=[],
        jailbreak_detected=False,
        prompt_tokens=None,  # should not appear
        completion_tokens=None,
        user="bob@tcu.org",
        session_id="s1",
    )

    record = captured_records[0]
    assert not hasattr(record, "audit_reason")
    assert not hasattr(record, "audit_prompt_tokens")
    # Empty list still exports (as an empty string) — it's a known scalar.
    assert record.audit_redacted_fields == ""


def test_session_event_exports_attachment_extras(captured_records):
    _make_logger().log_session_event(
        action="attachment.create",
        user="carol@tcu.org",
        session_id="s2",
        attachment_id="att-1",
        attachment_name="notes.txt",
        attachment_bytes=512,
    )

    record = captured_records[0]
    assert record.audit_event_type == "attachment.create"
    assert record.audit_attachment_id == "att-1"
    assert record.audit_attachment_name == "notes.txt"
    assert record.audit_attachment_bytes == 512


def test_disabled_toggle_skips_export_but_keeps_dataclass(captured_records):
    _make_logger(appinsights_enabled=False).log_chat(
        model_id="gpt-4.1",
        deployment_name="gpt-4.1",
        blocked_by="none",
        reason=None,
        redacted_fields=[],
        jailbreak_detected=False,
        prompt_tokens=1,
        completion_tokens=1,
        user="dave@tcu.org",
        session_id="s3",
    )

    record = captured_records[0]
    # Dataclass still flows to the file/console sinks ...
    assert hasattr(record, "audit_event")
    # ... but no audit_-prefixed customDimensions are emitted.
    assert not hasattr(record, "audit_user")
    assert not hasattr(record, "audit_event_type")
