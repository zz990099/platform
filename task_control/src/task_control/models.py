"""Private in-memory task records for Task Control."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from google.protobuf import message, timestamp_pb2

from command_platform.tasks.v1 import task_pb2
from command_platform_sdk import ActionSpec, Outcome
from command_platform_sdk.platform.contract.v1 import action_pb2


class GoalHandleLike(Protocol):
    """Client-side root Goal handle used by TaskManager."""

    @property
    def accepted(self) -> bool:
        """Return whether the remote server accepted the Goal."""
        ...

    @property
    def decision(self) -> action_pb2.SubmitDecision:
        """Return the definitive submit decision."""
        ...

    @property
    def reason(self) -> str:
        """Return the submit decision reason."""
        ...

    @property
    def goal_id(self) -> UUID:
        """Return the SDK-generated Goal identifier."""
        ...

    async def result(self, *, timeout: float) -> Outcome[Any]:
        """Wait once for the Goal result."""
        ...

    async def cancel(self, *, timeout: float = 2.0) -> action_pb2.CancelReply:
        """Request cooperative cancellation once."""
        ...


class ActionClientLike(Protocol):
    """Typed ActionClient surface required by TaskManager."""

    @property
    def uid(self) -> str:
        """Return the concrete Action UID."""
        ...

    @property
    def spec(self) -> ActionSpec[Any, Any, Any]:
        """Return the bound Action contract."""
        ...

    async def send_goal(
        self,
        goal: message.Message,
        *,
        feedback: Callable[[message.Message], None] | None = None,
        timeout: float,
    ) -> GoalHandleLike:
        """Submit one Goal and return its definitive client handle."""
        ...


@dataclass(slots=True)
class TaskRecord:
    """Mutable task state held in the two TaskManager indexes."""

    task_id: str
    request_id: str
    task_type: str
    params: message.Message
    status: task_pb2.TaskStatus
    revision: int
    reason: str
    created_at: timestamp_pb2.Timestamp
    registration_order: int
    started_at: timestamp_pb2.Timestamp | None = None
    finished_at: timestamp_pb2.Timestamp | None = None
    feedback: message.Message | None = None
    result: message.Message | None = None
    execution_task: asyncio.Task[None] | None = None
    submission_started: bool = False
    goal_handle: GoalHandleLike | None = None
    cancel_requested: bool = False
    cancel_attempted: bool = False
    result_wait_task: asyncio.Task[None] | None = None
    cancel_task: asyncio.Task[None] | None = None
    stop_reason: str | None = None
    stopped_at: float | None = None


__all__ = ["ActionClientLike", "GoalHandleLike", "TaskRecord"]
