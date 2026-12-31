"""Test-only Task Control process worker with deterministic fault injection."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import zenoh
from google.protobuf import message

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import task_control.__main__ as main_module
import task_control.server as server_module
from builtin_tasks import MoveToTask
from command_platform.builtin_tasks.v1 import move_to_pb2
from command_platform.devices.v1 import navigation_pb2
from command_platform.tasks.v1 import task_control_pb2, task_pb2
from command_platform_runtime import MetricsRegistry, SiteAdmissionGate
from command_platform_sdk import (
    ActionCallError,
    ActionClient,
    ActionResultTimeoutError,
    ActionSpec,
    GoalHandle,
    Node,
    Outcome,
    Publisher,
    SubmissionUnknown,
)
from command_platform_sdk.platform.contract.v1 import action_pb2
from task_control import TaskControlConfig, TaskControlServer, TaskRegistry
from task_control.models import GoalHandleLike
from task_devkit import TaskDefinition
from tests.support.task_control_scenarios import (
    FILE_CLOCK_REQUEST,
    STAGE_TC_AFTER_SEND,
    STAGE_TC_BEFORE_CANCEL_SEND,
    STAGE_TC_BEFORE_SEND,
    STAGE_TC_CANCEL_DENIED,
    STAGE_TC_CANCEL_REPLY,
    STAGE_TC_CANCEL_REPLY_UNKNOWN,
    STAGE_TC_CLOSED,
    STAGE_TC_DROPPED_TERMINAL,
    STAGE_TC_RESULT_TIMEOUT,
    STAGE_TC_STOP_ACCEPTING,
    STAGE_TC_SUBMIT_ACCEPTED,
    TAG_SUBMIT_UNKNOWN,
    TC_AFTER_SEND_TAGS,
    TC_BEFORE_SEND_TAGS,
    TC_CANCEL_DENIED_TAGS,
    TC_CANCEL_REPLY_UNKNOWN_TAGS,
    TC_DROP_TERMINAL_TAGS,
    TC_LATE_CANCEL_TAGS,
    TC_RESULT_TIMEOUT_COUNTS,
    reach_file,
    release_file,
    tag_from_speed,
)

_NAVIGATE_UID = "navigation/navigate"
_TERMINAL_STATUSES = frozenset(
    {
        int(task_pb2.TASK_STATUS_SUCCEEDED),
        int(task_pb2.TASK_STATUS_FAILED),
        int(task_pb2.TASK_STATUS_CANCELED),
    }
)
_STATUS_NAMES = {
    int(task_pb2.TASK_STATUS_UNSPECIFIED): "UNSPECIFIED",
    int(task_pb2.TASK_STATUS_PENDING): "PENDING",
    int(task_pb2.TASK_STATUS_RUNNING): "RUNNING",
    int(task_pb2.TASK_STATUS_CANCELING): "CANCELING",
    int(task_pb2.TASK_STATUS_SUCCEEDED): "SUCCEEDED",
    int(task_pb2.TASK_STATUS_FAILED): "FAILED",
    int(task_pb2.TASK_STATUS_CANCELED): "CANCELED",
    int(task_pb2.TASK_STATUS_UNKNOWN): "UNKNOWN",
}
_DECISION_NAMES = {
    int(action_pb2.SUBMIT_DECISION_UNSPECIFIED): "UNSPECIFIED",
    int(action_pb2.SUBMIT_DECISION_ACCEPTED): "ACCEPTED",
    int(action_pb2.SUBMIT_DECISION_REJECTED): "REJECTED",
    int(action_pb2.SUBMIT_DECISION_BUSY): "BUSY",
    int(action_pb2.SUBMIT_DECISION_GOAL_CONFLICT): "GOAL_CONFLICT",
}
_CANCEL_DECISION_NAMES = {
    int(action_pb2.CANCEL_DECISION_UNSPECIFIED): "UNSPECIFIED",
    int(action_pb2.CANCEL_DECISION_ACCEPTED): "ACCEPTED",
    int(action_pb2.CANCEL_DECISION_DENIED): "DENIED",
    int(action_pb2.CANCEL_DECISION_UNKNOWN_GOAL): "UNKNOWN_GOAL",
}


def _atomic_write_json(path: Path, payload: dict[str, object]) -> None:
    rendered = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    if any(
        marker in rendered
        for marker in ("BEGIN PRIVATE KEY", "BEGIN RSA PRIVATE KEY", "connect_private_key")
    ):
        raise AssertionError("worker report contains a private-key marker")
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(rendered, encoding="utf-8")
    temporary.replace(path)


async def _wait_for_file(path: Path, *, timeout: float = 30.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not path.is_file():
        if loop.time() >= deadline:
            raise TimeoutError(f"timed out waiting for barrier {path.name}")
        await asyncio.sleep(0.01)


async def _reach_and_wait(control_dir: Path, stage: str, tag: int) -> None:
    path = reach_file(control_dir, stage, tag)
    _atomic_write_json(path, {"stage": stage, "tag": tag, "pid": os.getpid()})
    await _wait_for_file(release_file(control_dir, stage, tag))


class _ManualClock:
    def __init__(self, initial: float) -> None:
        self._value = float(initial)
        self._lock = threading.Lock()

    def now(self) -> float:
        with self._lock:
            return self._value

    def advance_to(self, target: float) -> float:
        with self._lock:
            if target > self._value:
                self._value = target
            return self._value


@dataclass(slots=True)
class _FaultState:
    control_dir: Path
    delayed_submit: bool = False
    send_calls: dict[str, int] = field(default_factory=dict[str, int])
    result_calls: dict[str, int] = field(default_factory=dict[str, int])
    cancel_calls: dict[str, int] = field(default_factory=dict[str, int])
    task_tags: dict[str, int] = field(default_factory=dict[str, int])
    task_send_handles: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    cancel_replies: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    snapshots: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    dropped_events: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    action_client_uids: list[str] = field(default_factory=list[str])
    delayed_submissions: list[asyncio.Task[None]] = field(default_factory=list[asyncio.Task[None]])
    delayed_results: list[dict[str, object]] = field(default_factory=list[dict[str, object]])

    def bump(self, mapping: dict[str, int], task_id: str) -> int:
        value = mapping.get(task_id, 0) + 1
        mapping[task_id] = value
        return value


class _FaultHandle:
    def __init__(
        self,
        *,
        real: GoalHandle[Any, Any, Any],
        tag: int,
        task_id: str,
        state: _FaultState,
    ) -> None:
        self._real = real
        self._tag = tag
        self._task_id = task_id
        self._state = state

    @property
    def accepted(self) -> bool:
        return self._real.accepted

    @property
    def decision(self) -> action_pb2.SubmitDecision:
        return self._real.decision

    @property
    def reason(self) -> str:
        return self._real.reason

    @property
    def goal_id(self) -> UUID:
        return self._real.goal_id

    async def result(self, *, timeout: float) -> Outcome[Any]:
        count = self._state.bump(self._state.result_calls, self._task_id)
        _atomic_write_json(
            self._state.control_dir / f"result-call-{self._task_id}-{count}.json",
            {
                "task_id": self._task_id,
                "goal_id": str(self._real.goal_id),
                "task_tag": self._tag,
                "call": count,
            },
        )
        timeout_count = TC_RESULT_TIMEOUT_COUNTS.get(self._tag, 0)
        if count <= timeout_count:
            stage = f"{STAGE_TC_RESULT_TIMEOUT}-{count}"
            _atomic_write_json(
                reach_file(self._state.control_dir, stage, self._tag),
                {
                    "task_id": self._task_id,
                    "goal_id": str(self._real.goal_id),
                    "tag": self._tag,
                    "call": count,
                },
            )
            raise ActionResultTimeoutError(reason="INJECTED_TIMEOUT")
        return await self._real.result(timeout=timeout)

    async def cancel(self, *, timeout: float = 2.0) -> action_pb2.CancelReply:
        count = self._state.bump(self._state.cancel_calls, self._task_id)
        if self._tag in TC_CANCEL_DENIED_TAGS and count == 1:
            reply = action_pb2.CancelReply(
                decision=action_pb2.CANCEL_DECISION_DENIED,
                reason="MOCK_DENIED",
            )
            _atomic_write_json(
                reach_file(self._state.control_dir, STAGE_TC_CANCEL_DENIED, self._tag),
                {
                    "task_id": self._task_id,
                    "goal_id": str(self._real.goal_id),
                    "tag": self._tag,
                    "call": count,
                },
            )
            self._state.cancel_replies.append(
                {
                    "task_id": self._task_id,
                    "tag": self._tag,
                    "decision": _CANCEL_DECISION_NAMES[int(reply.decision)],
                    "reason": reply.reason,
                }
            )
            return reply
        if self._tag in TC_CANCEL_REPLY_UNKNOWN_TAGS and count == 1:
            real_reply = await self._real.cancel(timeout=timeout)
            _atomic_write_json(
                reach_file(self._state.control_dir, STAGE_TC_CANCEL_REPLY_UNKNOWN, self._tag),
                {
                    "task_id": self._task_id,
                    "goal_id": str(self._real.goal_id),
                    "tag": self._tag,
                    "call": count,
                    "decision": _CANCEL_DECISION_NAMES.get(
                        int(real_reply.decision),
                        f"UNKNOWN_{int(real_reply.decision)}",
                    ),
                },
            )
            raise ActionCallError(
                "injected cancel reply loss",
                reason="INJECTED_CANCEL_REPLY_UNKNOWN",
            )
        if self._tag in TC_LATE_CANCEL_TAGS:
            stage = STAGE_TC_BEFORE_CANCEL_SEND
            _atomic_write_json(
                reach_file(self._state.control_dir, stage, self._tag),
                {
                    "task_id": self._task_id,
                    "goal_id": str(self._real.goal_id),
                    "call": count,
                },
            )
            await _wait_for_file(release_file(self._state.control_dir, stage, self._tag))
        reply = await self._real.cancel(timeout=timeout)
        decision_name = _CANCEL_DECISION_NAMES.get(
            int(reply.decision),
            f"UNKNOWN_{int(reply.decision)}",
        )
        _atomic_write_json(
            reach_file(self._state.control_dir, STAGE_TC_CANCEL_REPLY, self._tag),
            {
                "task_id": self._task_id,
                "tag": self._tag,
                "decision": decision_name,
                "reason": reply.reason,
            },
        )
        self._state.cancel_replies.append(
            {
                "task_id": self._task_id,
                "tag": self._tag,
                "decision": decision_name,
                "reason": reply.reason,
            }
        )
        return reply


class _FaultActionClient:
    def __init__(
        self,
        real: ActionClient[Any, Any, Any],
        state: _FaultState,
    ) -> None:
        self._real = real
        self._state = state

    @property
    def uid(self) -> str:
        return self._real.uid

    @property
    def spec(self) -> ActionSpec[Any, Any, Any]:
        return self._real.spec

    async def _wait_matching(self) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 10.0
        while not bool(self._real.is_matching):
            if loop.time() >= deadline:
                raise TimeoutError(f"action client {self.uid!r} did not become matching")
            await asyncio.sleep(0.01)

    async def send_goal(
        self,
        goal: message.Message,
        *,
        feedback: Callable[[message.Message], None] | None = None,
        timeout: float,
    ) -> GoalHandleLike:
        await self._wait_matching()
        navigate_goal = cast(navigation_pb2.NavigateGoal, goal)
        tag = tag_from_speed(navigate_goal.speed_mps)
        task_id = navigate_goal.header.task_id
        self._state.task_tags[task_id] = tag
        self._state.bump(self._state.send_calls, task_id)

        if tag in TC_BEFORE_SEND_TAGS:
            await _reach_and_wait(self._state.control_dir, STAGE_TC_BEFORE_SEND, tag)

        if self._state.delayed_submit and tag == TAG_SUBMIT_UNKNOWN:
            delivery = asyncio.create_task(
                self._deliver_after_release(
                    goal=goal,
                    feedback=feedback,
                    timeout=timeout,
                    task_id=task_id,
                    tag=tag,
                )
            )
            self._state.delayed_submissions.append(delivery)
            _atomic_write_json(
                self._state.control_dir / f"delayed-submit-queued-{task_id}.json",
                {
                    "task_id": task_id,
                    "tag": tag,
                },
            )
            raise SubmissionUnknown(reason="INJECTED_DELAYED_DELIVERY")

        real_handle = await self._real.send_goal(
            goal,
            feedback=feedback,
            timeout=timeout,
        )
        self._state.task_send_handles.append(
            {
                "task_id": task_id,
                "tag": tag,
                "accepted": real_handle.accepted,
                "decision": _DECISION_NAMES.get(
                    int(real_handle.decision),
                    f"UNKNOWN_{int(real_handle.decision)}",
                ),
                "reason": real_handle.reason,
                "goal_id": str(real_handle.goal_id),
            }
        )

        if tag == TAG_SUBMIT_UNKNOWN:
            stage = STAGE_TC_SUBMIT_ACCEPTED
            _atomic_write_json(
                reach_file(self._state.control_dir, stage, tag),
                {
                    "task_id": task_id,
                    "goal_id": str(real_handle.goal_id),
                    "accepted": real_handle.accepted,
                },
            )
            raise SubmissionUnknown(reason="INJECTED_LOST_REPLY")

        if tag in TC_AFTER_SEND_TAGS:
            stage = STAGE_TC_AFTER_SEND
            _atomic_write_json(
                reach_file(self._state.control_dir, stage, tag),
                {
                    "task_id": task_id,
                    "goal_id": str(real_handle.goal_id),
                    "accepted": real_handle.accepted,
                },
            )
            await _wait_for_file(release_file(self._state.control_dir, stage, tag))

        return _FaultHandle(
            real=real_handle,
            tag=tag,
            task_id=task_id,
            state=self._state,
        )

    async def _deliver_after_release(
        self,
        *,
        goal: message.Message,
        feedback: Callable[[message.Message], None] | None,
        timeout: float,
        task_id: str,
        tag: int,
    ) -> None:
        release_path = self._state.control_dir / f"release-delayed-submit-{task_id}.json"
        await _wait_for_file(release_path)
        real_handle = await self._real.send_goal(
            goal,
            feedback=feedback,
            timeout=max(timeout, 10.0),
        )
        entry: dict[str, object] = {
            "task_id": task_id,
            "tag": tag,
            "accepted": real_handle.accepted,
            "decision": _DECISION_NAMES.get(
                int(real_handle.decision),
                f"UNKNOWN_{int(real_handle.decision)}",
            ),
            "reason": real_handle.reason,
            "goal_id": str(real_handle.goal_id),
        }
        self._state.task_send_handles.append(entry)
        self._state.delayed_results.append(entry)
        _atomic_write_json(
            self._state.control_dir / f"delayed-submit-result-{task_id}.json",
            entry,
        )


class _FaultNode:
    state: _FaultState | None = None

    def __init__(self, name: str, session: zenoh.Session) -> None:
        self._real = Node(name, session)
        if self.state is None:
            raise RuntimeError("fault node state was not configured")
        self._state = self.state

    @property
    def is_closed(self) -> bool:
        return self._real.is_closed

    def create_action_client(self, uid: str, spec: Any) -> Any:
        client = self._real.create_action_client(uid, spec)
        if uid not in self._state.action_client_uids:
            self._state.action_client_uids.append(uid)
        if uid == _NAVIGATE_UID:
            return _FaultActionClient(client, self._state)
        return client

    def create_publisher(self, uid: str, message_type: Any) -> Any:
        return self._real.create_publisher(uid, message_type)

    def create_service(self, uid: str, spec: Any, handler: Any) -> Any:
        return self._real.create_service(uid, spec, handler)

    async def close(self) -> None:
        await self._real.close()


@dataclass(frozen=True, slots=True)
class _EntryPoint:
    name: str
    value: str
    target: type[TaskDefinition[Any, Any]]

    def load(self) -> object:
        return self.target


class _SharedMoveTask(TaskDefinition[move_to_pb2.MoveToParams, navigation_pb2.NavigateGoal]):
    task_type = "shared_move"
    display_name = "Shared move"
    description = "Third-party style task sharing navigation/navigate"
    params_type = move_to_pb2.MoveToParams
    action_uid = _NAVIGATE_UID
    action_spec = MoveToTask.action_spec

    def build_goal(self, params: move_to_pb2.MoveToParams) -> navigation_pb2.NavigateGoal:
        goal = navigation_pb2.NavigateGoal(
            device_id=params.device_id,
            speed_mps=params.speed_mps,
        )
        goal.target.CopyFrom(params.target)
        return goal


class _RejectMoveTask(TaskDefinition[move_to_pb2.MoveToParams, navigation_pb2.NavigateGoal]):
    task_type = "reject_move"
    display_name = "Reject move"
    description = "Builds a Goal rejected by the Device Manager admission check"
    params_type = move_to_pb2.MoveToParams
    action_uid = _NAVIGATE_UID
    action_spec = MoveToTask.action_spec

    def build_goal(self, params: move_to_pb2.MoveToParams) -> navigation_pb2.NavigateGoal:
        goal = navigation_pb2.NavigateGoal(
            device_id="",
            speed_mps=params.speed_mps,
        )
        goal.target.CopyFrom(params.target)
        return goal


def _registry() -> TaskRegistry:
    return TaskRegistry.load(
        entry_points=(
            _EntryPoint("move_to", "builtin_tasks.move_to:MoveToTask", MoveToTask),
            _EntryPoint("shared_move", "test_support:SharedMoveTask", _SharedMoveTask),
            _EntryPoint("reject_move", "test_support:RejectMoveTask", _RejectMoveTask),
        )
    )


def _task_summary(summary: task_pb2.TaskSummary) -> dict[str, object]:
    return {
        "task_id": summary.task_id,
        "task_type": summary.task_type,
        "status": _STATUS_NAMES.get(int(summary.status), f"UNKNOWN_{int(summary.status)}"),
        "revision": int(summary.revision),
        "reason": summary.reason,
        "has_feedback": summary.HasField("feedback"),
        "has_started_at": summary.HasField("started_at"),
        "has_finished_at": summary.HasField("finished_at"),
    }


async def _clock_control(
    *,
    control_dir: Path,
    clock: _ManualClock,
) -> None:
    request_path = control_dir / FILE_CLOCK_REQUEST
    last_sequence = 0
    while True:
        if request_path.is_file():
            raw: object = json.loads(request_path.read_text(encoding="utf-8"))
            data = cast(dict[str, object], raw)
            sequence = int(cast(int, data["sequence"]))
            if sequence > last_sequence:
                applied = clock.advance_to(float(cast(float, data["value"])))
                _atomic_write_json(
                    control_dir / f"clock-ack-{sequence}.json",
                    {"sequence": sequence, "value": applied},
                )
                last_sequence = sequence
        await asyncio.sleep(0.01)


async def _run(args: argparse.Namespace) -> None:
    endpoint = str(args.endpoint)
    control_dir = cast(Path, args.control_dir)
    report_path = cast(Path, args.report)
    ready_file = cast(Path | None, args.ready_file)
    max_tasks = int(args.max_tasks)
    result_timeout_s = float(args.result_timeout)
    control_dir.mkdir(parents=True, exist_ok=True)

    manual_clock = None if bool(args.real_clock) else _ManualClock(1000.0)
    clock: Callable[[], float] = time.monotonic if manual_clock is None else manual_clock.now
    site_control_dir = cast(Path | None, args.site_control_dir)
    metrics_port = cast(int | None, args.metrics_port)
    state = _FaultState(
        control_dir=control_dir,
        delayed_submit=bool(args.delay_submit_unknown),
    )
    _FaultNode.state = state
    cast(Any, server_module).Node = _FaultNode

    original_manager = cast(Any, server_module).TaskManager

    def manager_factory(*manager_args: Any, **manager_kwargs: Any) -> Any:
        manager_kwargs["clock"] = clock
        return original_manager(*manager_args, **manager_kwargs)

    cast(Any, server_module).TaskManager = manager_factory

    original_publish = cast(
        Callable[[Publisher[Any], message.Message], None],
        Publisher.publish,  # pyright: ignore[reportUnknownMemberType]
    )

    def publish_with_faults(
        publisher: Publisher[Any],
        message_value: message.Message,
    ) -> None:
        if isinstance(message_value, task_pb2.TaskSummary):
            summary = message_value
            tag = state.task_tags.get(summary.task_id)
            terminal = int(summary.status) in _TERMINAL_STATUSES
            dropped = tag in TC_DROP_TERMINAL_TAGS and terminal
            entry: dict[str, object] = {
                "time": time.monotonic(),
                "task_id": summary.task_id,
                "tag": tag,
                "status": _STATUS_NAMES.get(
                    int(summary.status),
                    f"UNKNOWN_{int(summary.status)}",
                ),
                "revision": int(summary.revision),
                "reason": summary.reason,
                "dropped": dropped,
            }
            state.snapshots.append(entry)
            if dropped:
                state.dropped_events.append(entry)
                if tag is not None:
                    _atomic_write_json(
                        reach_file(control_dir, STAGE_TC_DROPPED_TERMINAL, tag),
                        entry,
                    )
                return
        original_publish(publisher, message_value)

    cast(Any, Publisher).publish = publish_with_faults

    captured: dict[str, object] = {}
    original_start = TaskControlServer.start

    async def start_with_capture(
        config: TaskControlConfig,
        *,
        session: zenoh.Session,
        registry: TaskRegistry | None = None,
        site_admission: SiteAdmissionGate | None = None,
        metrics: MetricsRegistry | None = None,
    ) -> TaskControlServer:
        del registry
        server = await original_start(
            config,
            session=session,
            registry=_registry(),
            site_admission=site_admission,
            metrics=metrics,
        )
        captured["server"] = server
        return server

    cast(Any, TaskControlServer).start = staticmethod(start_with_capture)
    original_stop_accepting = TaskControlServer.stop_accepting

    def stop_accepting_with_marker(server: TaskControlServer) -> None:
        original_stop_accepting(server)
        _atomic_write_json(
            reach_file(control_dir, STAGE_TC_STOP_ACCEPTING, 0),
            {"pid": os.getpid(), "time": time.monotonic()},
        )

    cast(Any, TaskControlServer).stop_accepting = stop_accepting_with_marker
    original_open_session = cast(Any, main_module).open_session

    async def open_with_capture(config: zenoh.Config) -> zenoh.Session:
        session = cast(zenoh.Session, await original_open_session(config))
        captured["session"] = session
        return session

    cast(Any, main_module).open_session = open_with_capture

    config = TaskControlConfig(
        max_tasks=max_tasks,
        result_timeout_s=result_timeout_s,
        router_endpoint=endpoint,
    )
    clock_task = (
        None
        if manual_clock is None
        else asyncio.create_task(_clock_control(control_dir=control_dir, clock=manual_clock))
    )
    primary_error: BaseException | None = None
    try:
        if site_control_dir is None and metrics_port is None:
            await main_module._serve(  # pyright: ignore[reportPrivateUsage]
                config,
                ready_file,
            )
        else:
            await main_module._serve(  # pyright: ignore[reportPrivateUsage]
                config,
                ready_file,
                control_dir=site_control_dir,
                metrics_port=metrics_port,
            )
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        if clock_task is not None:
            clock_task.cancel()
            await asyncio.gather(clock_task, return_exceptions=True)
        server_value = captured.get("server")
        session_value = captured.get("session")
        server = server_value if isinstance(server_value, TaskControlServer) else None
        session = cast(zenoh.Session | None, session_value)
        final_summaries: list[dict[str, object]] = []
        active_count = 0
        background_count = 0
        if server is not None:
            final_summaries = [
                _task_summary(summary)
                for summary in server.manager.list_tasks(task_control_pb2.ListTasksRequest()).tasks
            ]
            active_count = server.manager.active_task_count
            background_count = len(
                cast(set[asyncio.Task[None]], cast(Any, server.manager)._background_tasks)
            )
        for delivery in state.delayed_submissions:
            if not delivery.done():
                delivery.cancel()
        if state.delayed_submissions:
            await asyncio.gather(*state.delayed_submissions, return_exceptions=True)
        _atomic_write_json(
            report_path,
            {
                "pid": os.getpid(),
                "role": "task_control",
                "primary_error": (
                    None
                    if primary_error is None
                    else f"{type(primary_error).__name__}: {primary_error}"
                ),
                "clock_value": clock(),
                "clock_mode": "real" if manual_clock is None else "manual",
                "send_calls": dict(state.send_calls),
                "action_client_uids": list(state.action_client_uids),
                "result_calls": dict(state.result_calls),
                "cancel_calls": dict(state.cancel_calls),
                "task_tags": dict(state.task_tags),
                "task_send_handles": list(state.task_send_handles),
                "cancel_replies": list(state.cancel_replies),
                "snapshots": list(state.snapshots),
                "dropped_events": list(state.dropped_events),
                "final_tasks": final_summaries,
                "active_task_count": active_count,
                "background_task_count": background_count,
                "delayed_submit_results": list(state.delayed_results),
                "runtime_closed": server.is_closed if server is not None else None,
                "node_closed": server.node.is_closed if server is not None else None,
                "session_closed": (
                    session.is_closed()  # pyright: ignore[reportUnknownMemberType]
                    if session is not None
                    else None
                ),
            },
        )
        _atomic_write_json(
            reach_file(control_dir, STAGE_TC_CLOSED, 0),
            {"pid": os.getpid(), "report": report_path.name},
        )


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--control-dir", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--ready-file", type=Path, default=None)
    parser.add_argument("--max-tasks", type=int, required=True)
    parser.add_argument("--result-timeout", type=float, required=True)
    parser.add_argument("--site-control-dir", type=Path, default=None)
    parser.add_argument("--metrics-port", type=int, default=None)
    parser.add_argument("--delay-submit-unknown", action="store_true")
    parser.add_argument("--real-clock", action="store_true")
    return parser.parse_args()


def main() -> None:
    """Run one isolated P5-06 Task Control worker."""
    args = _parse_args()
    asyncio.run(_run(args))


if __name__ == "__main__":
    main()
