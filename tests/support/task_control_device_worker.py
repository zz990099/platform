"""Test-only Device Manager process worker with deterministic Mock gates."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import zenoh

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import device_manager.runtime as runtime_module
from command_platform.common.v1 import geometry_pb2
from command_platform.devices.v1 import navigation_pb2
from command_platform_sdk import GoalContext, Outcome, open_session
from device_manager import DeviceManagerRuntime, load_device_manager_config
from device_manager.execution import (
    ClaimedActionExecutor,
    PendingClaimReason,
)
from mock_adapter import (
    DiscoveryAnnouncement,
    MockDiscovery,
    MockInstance,
    MockTransport,
)
from mock_adapter.motion import MockNavigationOperation
from tests.support.task_control_scenarios import (
    DEVICE_A,
    DEVICE_A_FRAME,
    DEVICE_A_Y,
    DEVICE_B,
    DEVICE_B_FRAME,
    DEVICE_B_Y,
    DM_AFTER_ENQUEUE_TAGS,
    DM_BEFORE_ENQUEUE_TAGS,
    DM_BEFORE_RESULT_REPLY_TAGS,
    DM_CANCEL_GATE_TAGS,
    DM_STOP_UNKNOWN_TAGS,
    SITE_ID,
    STAGE_DM_AFTER_ENQUEUE,
    STAGE_DM_BEFORE_ENQUEUE,
    STAGE_DM_BEFORE_RESULT_REPLY,
    STAGE_DM_ENQUEUED,
    STAGE_DM_STOP_CONFIRM,
    STAGE_DM_STOP_UNKNOWN,
    reach_file,
    release_file,
    tag_from_speed,
)

_GOAL_STATUS_NAMES = {
    0: "UNSPECIFIED",
    1: "ACCEPTED",
    2: "EXECUTING",
    3: "CANCELING",
    4: "SUCCEEDED",
    5: "CANCELED",
    6: "ABORTED",
}


def _client_config(endpoint: str) -> zenoh.Config:
    config: dict[str, object] = {
        "mode": "client",
        "connect": {"endpoints": [endpoint]},
        "scouting": {
            "multicast": {"enabled": False},
            "gossip": {"enabled": False},
        },
    }
    return zenoh.Config.from_json5(json.dumps(config))


def _atomic_write_json(path: Path, payload: dict[str, object]) -> None:
    rendered = json.dumps(payload, sort_keys=True, separators=(",", ":"))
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
    _atomic_write_json(
        reach_file(control_dir, stage, tag),
        {
            "stage": stage,
            "tag": tag,
            "pid": os.getpid(),
            "time": time.monotonic(),
        },
    )
    await _wait_for_file(release_file(control_dir, stage, tag))


async def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 10.0,
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise TimeoutError("condition was not met before timeout")
        await asyncio.sleep(0.01)


class _CancelGateContext:
    """GoalContext proxy that withholds cooperative cancel until explicitly released."""

    def __init__(
        self,
        inner: GoalContext[navigation_pb2.NavigateGoal, navigation_pb2.NavigateFeedback],
        *,
        control_dir: Path,
        tag: int,
    ) -> None:
        self._inner = inner
        self._control_dir = control_dir
        self._tag = tag
        self._reached = False

    @property
    def cancel_requested(self) -> bool:
        if not self._inner.cancel_requested:
            return False
        release = release_file(self._control_dir, STAGE_DM_STOP_CONFIRM, self._tag)
        if release.is_file():
            return True
        if not self._reached:
            self._reached = True
            _atomic_write_json(
                reach_file(self._control_dir, STAGE_DM_STOP_CONFIRM, self._tag),
                {
                    "stage": STAGE_DM_STOP_CONFIRM,
                    "tag": self._tag,
                    "pid": os.getpid(),
                    "time": time.monotonic(),
                },
            )
        return False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _local_pose(frame_id: str, x: float, y: float) -> geometry_pb2.Pose:
    return geometry_pb2.Pose(
        position=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(frame_id=frame_id, x=x, y=y, z=0.0)
        )
    )


def _announcement(
    *,
    group: str,
    device_id: str,
    pose: geometry_pb2.Pose,
) -> DiscoveryAnnouncement:
    return DiscoveryAnnouncement(
        group=group,
        device_id=device_id,
        name=f"mock-{device_id}",
        device_type="uav",
        connected=True,
        observed_at=100.0,
        pose=pose,
        battery_percent=90.0,
    )


def _install_hooks(
    *,
    control_dir: Path,
    commands: list[dict[str, object]],
    results: list[dict[str, object]],
    captured: dict[str, object],
) -> None:
    original_navigate = MockInstance.navigate

    async def gated_navigate(
        instance: MockInstance,
        context: GoalContext[navigation_pb2.NavigateGoal, navigation_pb2.NavigateFeedback],
    ) -> Outcome[navigation_pb2.NavigateResult]:
        tag = tag_from_speed(context.goal.speed_mps)
        if tag in DM_BEFORE_ENQUEUE_TAGS:
            await _reach_and_wait(control_dir, STAGE_DM_BEFORE_ENQUEUE, tag)
        return await original_navigate(instance, context)

    cast(Any, MockInstance).navigate = gated_navigate

    original_wait = MockNavigationOperation.wait_result

    async def gated_wait_result(
        operation: MockNavigationOperation,
        context: GoalContext[navigation_pb2.NavigateGoal, navigation_pb2.NavigateFeedback],
    ) -> Outcome[navigation_pb2.NavigateResult]:
        tag = tag_from_speed(operation.goal.speed_mps)
        task_id = operation.goal.header.task_id
        entry: dict[str, object] = {
            "sequence": len(commands) + 1,
            "task_id": task_id,
            "device_id": operation.goal.device_id,
            "tag": tag,
            "enqueued_at": time.monotonic(),
        }
        commands.append(entry)
        _atomic_write_json(
            reach_file(control_dir, STAGE_DM_ENQUEUED, tag),
            {
                "task_id": task_id,
                "tag": tag,
                "pid": os.getpid(),
                "time": time.monotonic(),
            },
        )
        if tag in DM_AFTER_ENQUEUE_TAGS:
            await _reach_and_wait(control_dir, STAGE_DM_AFTER_ENQUEUE, tag)
        if tag in DM_STOP_UNKNOWN_TAGS:
            await _reach_and_wait(control_dir, STAGE_DM_STOP_UNKNOWN, tag)
            entry["failed_session_id"] = operation.session.session_id
            operation.session.close()
            runtime_value = captured.get("runtime")
            if runtime_value is not None:
                discovery_resource = cast(
                    MockDiscovery,
                    cast(Any, runtime_value).manager.resources.get("discovery"),
                )
                device_id = operation.goal.device_id
                group = "a" if device_id == DEVICE_A else "b"
                frame = DEVICE_A_FRAME if device_id == DEVICE_A else DEVICE_B_FRAME
                y_value = DEVICE_A_Y if device_id == DEVICE_A else DEVICE_B_Y
                discovery_resource.publish(
                    _announcement(
                        group=group,
                        device_id=device_id,
                        pose=_local_pose(frame, 10.0, y_value),
                    )
                )

        effective_context: GoalContext[
            navigation_pb2.NavigateGoal,
            navigation_pb2.NavigateFeedback,
        ] = context
        if tag in DM_CANCEL_GATE_TAGS:
            effective_context = cast(
                GoalContext[navigation_pb2.NavigateGoal, navigation_pb2.NavigateFeedback],
                _CancelGateContext(context, control_dir=control_dir, tag=tag),
            )
        try:
            outcome = await original_wait(operation, effective_context)
        except BaseException as exc:
            entry["exception_type"] = type(exc).__name__
            for field_name in ("session_id", "operation_id"):
                value = getattr(exc, field_name, None)
                if isinstance(value, (int, str)) and str(value):
                    entry[field_name] = value
            raise
        entry["finished_at"] = time.monotonic()
        entry["status"] = _GOAL_STATUS_NAMES.get(int(outcome.status), str(outcome.status))
        entry["reason"] = outcome.reason
        entry["stop_reason"] = outcome.stop_reason
        return outcome

    cast(Any, MockNavigationOperation).wait_result = gated_wait_result

    original_execute = ClaimedActionExecutor.execute

    async def gated_execute(
        executor: ClaimedActionExecutor,
        route: Any,
        context: GoalContext[Any, Any],
    ) -> Outcome[Any]:
        outcome = await original_execute(executor, route, context)
        goal = cast(navigation_pb2.NavigateGoal, context.goal)
        tag = tag_from_speed(goal.speed_mps)
        if tag in DM_BEFORE_RESULT_REPLY_TAGS:
            await _reach_and_wait(control_dir, STAGE_DM_BEFORE_RESULT_REPLY, tag)
        results.append(
            {
                "task_id": goal.header.task_id,
                "device_id": goal.device_id,
                "tag": tag,
                "status": _GOAL_STATUS_NAMES.get(int(outcome.status), str(outcome.status)),
                "reason": outcome.reason,
                "stop_reason": outcome.stop_reason,
                "finished_at": time.monotonic(),
            }
        )
        return outcome

    cast(Any, ClaimedActionExecutor).execute = gated_execute

    original_executor_class = cast(Any, runtime_module).ClaimedActionExecutor

    def executor_factory(*args: Any, **kwargs: Any) -> ClaimedActionExecutor:
        executor = original_executor_class(*args, **kwargs)
        captured["executor"] = executor
        return executor

    cast(Any, runtime_module).ClaimedActionExecutor = executor_factory


def _pending_claims(executor: ClaimedActionExecutor) -> list[dict[str, object]]:
    reasons = executor.pending_claim_reasons
    rows: list[dict[str, object]] = []
    for claim in sorted(
        executor.pending_claims,
        key=lambda item: (item.site_id, item.resource_id, item.task_id, item.claim_id),
    ):
        reason = reasons.get(claim, PendingClaimReason.RELEASE_UNCONFIRMED)
        rows.append(
            {
                "site_id": claim.site_id,
                "resource_id": claim.resource_id,
                "task_id": claim.task_id,
                "claim_id": claim.claim_id,
                "reason": reason.value,
            }
        )
    return rows


async def _run(args: argparse.Namespace) -> None:
    endpoint = str(args.endpoint)
    control_dir = cast(Path, args.control_dir)
    config_path = cast(Path, args.config)
    report_path = cast(Path, args.report)
    ready_file = cast(Path, args.ready_file)
    control_dir.mkdir(parents=True, exist_ok=True)

    commands: list[dict[str, object]] = []
    results: list[dict[str, object]] = []
    captured: dict[str, object] = {}
    _install_hooks(
        control_dir=control_dir,
        commands=commands,
        results=results,
        captured=captured,
    )

    session = await open_session(_client_config(endpoint))
    runtime: DeviceManagerRuntime | None = None
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed: list[signal.Signals] = []
    try:
        runtime = await DeviceManagerRuntime.start(
            load_device_manager_config(config_path),
            session=session,
            site_id=SITE_ID,
        )
        captured["runtime"] = runtime
        discovery = cast(MockDiscovery, runtime.manager.resources.get("discovery"))
        discovery.publish(
            _announcement(
                group="a",
                device_id=DEVICE_A,
                pose=_local_pose(DEVICE_A_FRAME, 10.0, DEVICE_A_Y),
            )
        )
        discovery.publish(
            _announcement(
                group="b",
                device_id=DEVICE_B,
                pose=_local_pose(DEVICE_B_FRAME, 10.0, DEVICE_B_Y),
            )
        )
        await _wait_until(
            lambda: (
                len(runtime.index.devices) == 2
                and runtime.index.get_state(DEVICE_A) is not None
                and runtime.index.get_state(DEVICE_B) is not None
                and bool(cast(Any, runtime.index.get_state(DEVICE_A)).connected)
                and bool(cast(Any, runtime.index.get_state(DEVICE_B)).connected)
            )
        )
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
            installed.append(sig)
        _atomic_write_json(
            ready_file,
            {
                "pid": os.getpid(),
                "role": "device_manager",
                "site_id": SITE_ID,
                "devices": [DEVICE_A, DEVICE_B],
            },
        )
        await stop.wait()

        active_operations: dict[str, int | None] = {}
        session_states: dict[str, object] = {}
        for device_id in (DEVICE_A, DEVICE_B):
            instance = cast(MockInstance, runtime.index.get(device_id))
            device_session = instance.session
            active_operations[device_id] = (
                None if device_session is None else device_session.active_operation_count
            )
            session_states[device_id] = (
                None
                if device_session is None
                else {
                    "connected": device_session.connected,
                    "closed": device_session.closed,
                    "session_id": device_session.session_id,
                }
            )
        executor = cast(ClaimedActionExecutor | None, captured.get("executor"))
        pending_before_close = [] if executor is None else _pending_claims(executor)
        transport = cast(MockTransport, runtime.manager.resources.get("bus"))
        discovery_resource = cast(MockDiscovery, runtime.manager.resources.get("discovery"))

        await runtime.close()
        runtime_closed = runtime.is_closed
        node_closed = runtime.node.is_closed
        session_open_after_runtime_close = not session.is_closed()  # pyright: ignore[reportUnknownMemberType]
        transport_closed = transport.is_closed
        discovery_closed = discovery_resource.is_closed
        active_sessions_after_close = transport.active_session_count
        session.close()  # pyright: ignore[reportUnknownMemberType]

        _atomic_write_json(
            report_path,
            {
                "pid": os.getpid(),
                "role": "device_manager",
                "commands": commands,
                "results": results,
                "active_operations_before_close": active_operations,
                "session_states_before_close": session_states,
                "pending_claims_before_close": pending_before_close,
                "runtime_closed": runtime_closed,
                "node_closed": node_closed,
                "session_open_after_runtime_close": session_open_after_runtime_close,
                "transport_closed": transport_closed,
                "discovery_closed": discovery_closed,
                "active_sessions_after_close": active_sessions_after_close,
            },
        )
    finally:
        for sig in installed:
            loop.remove_signal_handler(sig)
        if runtime is not None and not runtime.is_closed:
            await runtime.close()
        if not session.is_closed():  # pyright: ignore[reportUnknownMemberType]
            session.close()  # pyright: ignore[reportUnknownMemberType]


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--control-dir", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--ready-file", type=Path, required=True)
    return parser.parse_args()


def main() -> None:
    """Run one isolated P5-06 Device Manager worker."""
    args = _parse_args()
    asyncio.run(_run(args))


if __name__ == "__main__":
    main()
