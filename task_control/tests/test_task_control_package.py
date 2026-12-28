"""Package-local checks for the Task Control core package."""

from __future__ import annotations

import pytest

import task_control

pytestmark = pytest.mark.unit


def test_task_control_exports_version_and_registry_api() -> None:
    """The package currently exposes only the task registry boundary."""
    assert task_control.__version__ == "0.1.0"
    assert set(task_control.__all__) == {
        "ActiveTasksError",
        "TASK_PLUGIN_GROUP",
        "TaskControlConfig",
        "TaskControlConfigError",
        "TaskControlError",
        "TaskControlReason",
        "TaskManager",
        "TaskRegistry",
        "TaskRegistryError",
        "TaskControlServer",
        "__version__",
        "load_task_control_config",
        "parse_task_control_config",
    }
