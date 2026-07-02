"""Tests for quieting the chatty Azure/OpenTelemetry loggers.

The Azure Monitor exporter and friends log at INFO on every flush; those lines
flood the App Service log stream. `_quiet_telemetry_loggers` raises them to the
configured `telemetry_log_level` (default WARNING) without affecting export.

Run with: python -m pytest tests/ (requires pytest installed locally).
"""
from __future__ import annotations

import logging

import pytest

from config import Settings
from main import _NOISY_TELEMETRY_LOGGERS, _quiet_telemetry_loggers


@pytest.fixture
def restore_logger_levels():
    """Snapshot and restore the levels we mutate so tests don't leak state."""
    saved = {name: logging.getLogger(name).level for name in _NOISY_TELEMETRY_LOGGERS}
    try:
        yield
    finally:
        for name, level in saved.items():
            logging.getLogger(name).setLevel(level)


def test_default_quiets_to_warning(restore_logger_levels):
    _quiet_telemetry_loggers(Settings())
    for name in _NOISY_TELEMETRY_LOGGERS:
        assert logging.getLogger(name).level == logging.WARNING


def test_respects_override_level(restore_logger_levels):
    _quiet_telemetry_loggers(Settings(telemetry_log_level="INFO"))
    for name in _NOISY_TELEMETRY_LOGGERS:
        assert logging.getLogger(name).level == logging.INFO


def test_invalid_level_falls_back_to_warning(restore_logger_levels):
    _quiet_telemetry_loggers(Settings(telemetry_log_level="not-a-level"))
    for name in _NOISY_TELEMETRY_LOGGERS:
        assert logging.getLogger(name).level == logging.WARNING


def test_exporter_logger_is_covered():
    # The confirmed source of the "Transmission succeeded" spam must be in scope.
    assert "azure.monitor.opentelemetry.exporter" in _NOISY_TELEMETRY_LOGGERS
