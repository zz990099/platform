"""Dependency-free runtime support shared by deployed command-platform processes."""

from command_platform_runtime.metrics import PROCESS_METRICS, MetricsRegistry, MetricsServer
from command_platform_runtime.site_control import (
    ControlDecision,
    LocalCommand,
    SiteAdmissionGate,
    SiteAdmissionSnapshot,
    SiteControlError,
    SiteControlStore,
    SiteControlWatcher,
    SiteDrainingError,
    SiteState,
)
from command_platform_runtime.structured_logging import (
    JsonLogFormatter,
    configure_structured_logging,
    correlation_fields,
)

__version__ = "0.1.0"

__all__ = [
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
]
