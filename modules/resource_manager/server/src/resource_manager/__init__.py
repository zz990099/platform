"""In-memory resource arbitration package."""

from resource_manager.config import (
    ResourceManagerConfig,
    ResourceManagerConfigError,
    load_resource_manager_config,
    parse_resource_manager_config,
)
from resource_manager.server import ResourceManagerRuntime
from resource_manager.store import (
    ActiveSnapshot,
    MemoryResourceStore,
    RecentDecision,
    RecentSnapshot,
)

__version__ = "0.1.0"

__all__ = [
    "ActiveSnapshot",
    "MemoryResourceStore",
    "RecentDecision",
    "RecentSnapshot",
    "ResourceManagerConfig",
    "ResourceManagerConfigError",
    "ResourceManagerRuntime",
    "__version__",
    "load_resource_manager_config",
    "parse_resource_manager_config",
]
