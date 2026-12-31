"""Package-local checks for Resource Manager."""

from __future__ import annotations

import pytest

import resource_manager

pytestmark = pytest.mark.unit


def test_resource_manager_exports_version_and_store_api() -> None:
    """The package exposes its locked version and memory store API."""
    assert resource_manager.__version__ == "0.1.0"
    assert set(resource_manager.__all__) == {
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
    }
