"""Package-local checks for the public Task DevKit."""

from __future__ import annotations

import pytest

import task_devkit

pytestmark = pytest.mark.unit


def test_task_devkit_exports_version_and_public_api() -> None:
    """The package exposes only the frozen public definition interface."""
    assert task_devkit.__version__ == "0.1.0"
    assert set(task_devkit.__all__) == {
        "InvalidTaskParams",
        "TaskDefinition",
        "__version__",
    }
