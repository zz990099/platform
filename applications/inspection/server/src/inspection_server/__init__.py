"""Standalone inspection example server."""

from inspection_server.config import InspectionServerSettings, load_settings
from inspection_server.server import InspectionServer

__version__ = "0.1.0"

__all__ = [
    "InspectionServer",
    "InspectionServerSettings",
    "__version__",
    "load_settings",
]
