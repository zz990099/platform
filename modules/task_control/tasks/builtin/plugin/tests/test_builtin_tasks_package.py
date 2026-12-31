"""Package-local checks for built-in task definitions."""

from __future__ import annotations

from importlib import metadata

import pytest

import builtin_tasks
from builtin_tasks import MoveToTask

pytestmark = pytest.mark.unit


def test_builtin_tasks_exports_version_and_move_to() -> None:
    """The package exports its locked version and built-in definition."""
    assert builtin_tasks.__version__ == "0.1.0"
    assert set(builtin_tasks.__all__) == {"MoveToTask", "__version__"}


def test_move_to_is_discoverable_through_the_task_entry_point_group() -> None:
    """Installing the built-in package registers exactly one move_to entry point."""
    entries = list(metadata.entry_points(group="command_platform.tasks", name="move_to"))
    assert len(entries) == 1
    assert entries[0].value == "builtin_tasks.move_to:MoveToTask"
    assert entries[0].load() is MoveToTask
