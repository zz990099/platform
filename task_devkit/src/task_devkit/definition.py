"""Public TaskDefinition interface for trusted task plugins."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from google.protobuf import message

from command_platform_sdk import ActionSpec


class InvalidTaskParams(ValueError):
    """Raised when a task definition synchronously rejects business parameters."""


class TaskDefinition[ParamsT: message.Message, GoalT: message.Message](ABC):
    """One stateless task type that validates params and constructs a root Goal."""

    task_type: str
    display_name: str
    description: str
    params_type: type[ParamsT]
    action_uid: str
    action_spec: ActionSpec[GoalT, Any, Any]

    @abstractmethod
    def build_goal(self, params: ParamsT) -> GoalT:
        """Validate one typed parameter message and return a fresh root Goal."""
        ...
