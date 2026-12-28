"""Task Control core package."""

from task_control.config import (
    TaskControlConfig,
    TaskControlConfigError,
    load_task_control_config,
    parse_task_control_config,
)
from task_control.manager import (
    TaskControlError,
    TaskControlReason,
    TaskManager,
)
from task_control.registry import TASK_PLUGIN_GROUP, TaskRegistry, TaskRegistryError
from task_control.server import ActiveTasksError, TaskControlServer

__version__ = "0.1.0"

__all__ = [
    "TASK_PLUGIN_GROUP",
    "ActiveTasksError",
    "TaskControlConfig",
    "TaskControlConfigError",
    "TaskControlError",
    "TaskControlReason",
    "TaskControlServer",
    "TaskManager",
    "TaskRegistry",
    "TaskRegistryError",
    "__version__",
    "load_task_control_config",
    "parse_task_control_config",
]
