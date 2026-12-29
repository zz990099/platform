"""Package-level exports for the dependency-free runtime support package."""

from __future__ import annotations

import pytest

import command_platform_runtime

pytestmark = pytest.mark.unit


def test_runtime_support_exports_public_contract_and_version() -> None:
    """Only local deployment control, metrics, and JSON logging helpers are public."""
    assert command_platform_runtime.__version__ == "0.1.0"
    assert set(command_platform_runtime.__all__) == {
        "PROCESS_METRICS",
        "ControlDecision",
        "JsonLogFormatter",
        "LocalCommand",
        "MetricsRegistry",
        "MetricsServer",
        "SiteAdmissionGate",
        "SiteAdmissionSnapshot",
        "SiteControlError",
        "SiteControlStore",
        "SiteControlWatcher",
        "SiteDrainingError",
        "SiteState",
        "__version__",
        "configure_structured_logging",
        "correlation_fields",
    }
