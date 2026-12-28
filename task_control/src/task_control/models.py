"""Private in-memory task records for Task Control."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from google.protobuf import message, timestamp_pb2

from command_platform.tasks.v1 import task_pb2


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
    stopped_at: float | None = None


__all__ = ["TaskRecord"]
