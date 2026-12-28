"""Task Control core package."""

from task_control.manager import (
    TaskControlError,
    TaskControlReason,
    TaskManager,
)
from task_control.registry import TASK_PLUGIN_GROUP, TaskRegistry, TaskRegistryError

__version__ = "0.1.0"

__all__ = [
    "TASK_PLUGIN_GROUP",
    "TaskControlError",
    "TaskControlReason",
    "TaskManager",
    "TaskRegistry",
    "TaskRegistryError",
    "__version__",
]
