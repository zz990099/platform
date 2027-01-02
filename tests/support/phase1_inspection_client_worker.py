"""Real SDK client process for the Stage 2 inspection process acceptance."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from collections.abc import Callable
from importlib.metadata import version
from pathlib import Path
from typing import cast

from command_platform.common.v1 import geometry_pb2, task_pb2
from command_platform.devices.v1 import navigation_pb2
from command_platform.inspection.v1 import inspection_pb2
from command_platform.inspection.v1.bindings import (
    INSPECTION_EXECUTE_SPEC,
    INSPECTION_EXECUTE_UID,
)
from command_platform_sdk import (
    ActionClient,
    ActionSpec,
    GoalHandle,
    Node,
    Outcome,
    client_session_config,
    open_session,
)
from command_platform_sdk.platform.contract.v1 import action_pb2

DEVICE_A = "UAV-001"
DEVICE_B = "UAV-002"
NAVIGATION_UID = "navigation/navigate"
_NAVIGATION_METHODS = navigation_pb2.DESCRIPTOR.services_by_name["Navigation"].methods_by_name
NAVIGATE_SPEC: ActionSpec[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
] = ActionSpec(
    _NAVIGATION_METHODS["Navigate"],
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
)

type InspectionClient = ActionClient[
    inspection_pb2.InspectionGoal,
    inspection_pb2.InspectionFeedback,
    inspection_pb2.InspectionResult,
]
type InspectionHandle = GoalHandle[
    inspection_pb2.InspectionGoal,
    inspection_pb2.InspectionFeedback,
    inspection_pb2.InspectionResult,
]
type NavClient = ActionClient[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
]
type NavHandle = GoalHandle[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
]
type FeedbackSink = Callable[[inspection_pb2.InspectionFeedback], None]

_STATUS_NAMES = {
    int(action_pb2.GOAL_STATUS_UNSPECIFIED): "UNSPECIFIED",
    int(action_pb2.GOAL_STATUS_ACCEPTED): "ACCEPTED",
    int(action_pb2.GOAL_STATUS_EXECUTING): "EXECUTING",
    int(action_pb2.GOAL_STATUS_CANCELING): "CANCELING",
    int(action_pb2.GOAL_STATUS_SUCCEEDED): "SUCCEEDED",
    int(action_pb2.GOAL_STATUS_CANCELED): "CANCELED",
    int(action_pb2.GOAL_STATUS_ABORTED): "ABORTED",
}


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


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


def _status_name(value: int) -> str:
    return _STATUS_NAMES.get(int(value), f"UNKNOWN_{int(value)}")


def _position_record(position: geometry_pb2.Position) -> dict[str, object]:
    branch = position.WhichOneof("value")
    if branch == "local":
        return {
            "branch": "local",
            "frame_id": position.local.frame_id,
            "x": position.local.x,
            "y": position.local.y,
            "z": position.local.z,
        }
    if branch == "geo":
        return {
            "branch": "geo",
            "latitude": position.geo.latitude,
            "longitude": position.geo.longitude,
            "altitude": position.geo.altitude,
        }
    return {"branch": "unset"}


def _feedback_record(
    feedback: inspection_pb2.InspectionFeedback,
) -> dict[str, object]:
    return {
        "completed_legs": feedback.completed_legs,
        "remaining_distance_m": feedback.remaining_distance_m,
        "active_target": _position_record(feedback.active_target),
    }


def _inspection_record(
    *,
    task_id: str,
    handle: InspectionHandle,
    outcome: Outcome[inspection_pb2.InspectionResult],
    feedback: list[dict[str, object]],
) -> dict[str, object]:
    result = outcome.result
    return {
        "goal_id": str(handle.goal_id),
        "task_id": task_id,
        "status": _status_name(outcome.status),
        "reason": outcome.reason,
        "stop_reason": outcome.stop_reason,
        "result": None
        if result is None
        else {
            "completed": result.completed,
            "completed_legs": result.completed_legs,
            "final_position": _position_record(result.final_position),
            "error_reason": result.error_reason,
        },
        "feedback": list(feedback),
    }


def _navigation_record(
    *,
    task_id: str,
    handle: NavHandle,
    outcome: Outcome[navigation_pb2.NavigateResult],
) -> dict[str, object]:
    result = outcome.result
    return {
        "goal_id": str(handle.goal_id),
        "task_id": task_id,
        "status": _status_name(outcome.status),
        "reason": outcome.reason,
        "stop_reason": outcome.stop_reason,
        "result": None
        if result is None
        else {
            "final_position": _position_record(result.final_position),
            "remaining_distance_m": result.remaining_distance_m,
        },
    }


def _frame_for(device_id: str) -> str:
    return "map2" if device_id == DEVICE_A else "map1"


def _position(device_id: str, x: float, y: float) -> geometry_pb2.Position:
    return geometry_pb2.Position(
        local=geometry_pb2.LocalPosition(
            frame_id=_frame_for(device_id),
            x=x,
            y=y,
            z=0.0,
        )
    )


def _inspection_goal(
    *,
    task_id: str,
    device_id: str,
    first: tuple[float, float],
    second: tuple[float, float] | None,
    behavior_tree_url: str = "",
) -> inspection_pb2.InspectionGoal:
    goal = inspection_pb2.InspectionGoal(
        header=task_pb2.TaskHeader(task_id=task_id),
        device_id=device_id,
        first=_position(device_id, *first),
        behavior_tree_url=behavior_tree_url,
    )
    if second is not None:
        goal.second.CopyFrom(_position(device_id, *second))
    return goal


def _navigation_goal(
    *,
    task_id: str,
    device_id: str,
    target: tuple[float, float],
) -> navigation_pb2.NavigateGoal:
    return navigation_pb2.NavigateGoal(
        header=task_pb2.TaskHeader(task_id=task_id),
        device_id=device_id,
        target=_position(device_id, *target),
        speed_mps=1.0,
    )


def _collector(records: list[dict[str, object]]) -> FeedbackSink:
    def receive(feedback: inspection_pb2.InspectionFeedback) -> None:
        records.append(_feedback_record(feedback))

    return receive


async def _wait_entered(
    control_dir: Path,
    *,
    task_id: str,
    device_id: str | None = None,
    timeout_s: float = 20.0,
) -> str:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        for path in sorted(control_dir.glob("entered-*.json")):
            try:
                raw: object = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(raw, dict):
                continue
            entry = cast(dict[str, object], raw)
            if entry.get("task_id") != task_id:
                continue
            if device_id is not None and entry.get("device_id") != device_id:
                continue
            goal_id = entry.get("goal_id")
            if isinstance(goal_id, str):
                return goal_id
        if loop.time() >= deadline:
            raise TimeoutError(f"timed out waiting for {task_id}/{device_id} to enter Mock")
        await asyncio.sleep(0.01)


def _release_gated_operation(control_dir: Path, goal_id: str) -> None:
    _atomic_write_json(
        control_dir / f"release-{goal_id}.json",
        {"goal_id": goal_id, "released": True},
    )


def _entered_task_ids(control_dir: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for path in sorted(control_dir.glob("entered-*.json")):
        try:
            raw: object = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(raw, dict):
            continue
        entry = cast(dict[str, object], raw)
        task_id = entry.get("task_id")
        goal_id = entry.get("goal_id")
        if isinstance(task_id, str) and isinstance(goal_id, str):
            values[goal_id] = task_id
    return values


async def _run_happy(
    client: InspectionClient,
    *,
    tree_url: str = "",
) -> dict[str, object]:
    feedback: list[dict[str, object]] = []
    goal = _inspection_goal(
        task_id="inspection-happy",
        device_id=DEVICE_A,
        first=(10.25, 5.0),
        second=(10.5, 5.0),
        behavior_tree_url=tree_url,
    )
    handle = await client.send_goal(goal, feedback=_collector(feedback), timeout=3.0)
    _require(handle.accepted, "happy two-leg root was not accepted")
    outcome = await handle.result(timeout=20.0)
    record = _inspection_record(
        task_id="inspection-happy",
        handle=handle,
        outcome=outcome,
        feedback=feedback,
    )
    _require(record["status"] == "SUCCEEDED", "happy two-leg root did not succeed")
    result = record["result"]
    _require(isinstance(result, dict), "happy two-leg root returned no business result")
    typed_result = cast(dict[str, object], result)
    _require(typed_result["completed"] is True, "happy result did not mark completion")
    _require(typed_result["completed_legs"] == 2, "happy result did not complete two legs")
    return record


async def _run_concurrent(
    client: InspectionClient,
    *,
    control_dir: Path,
    tree_a: str = "",
    tree_b: str = "",
) -> dict[str, object]:
    steps: list[str] = []
    a_feedback: list[dict[str, object]] = []
    b_feedback: list[dict[str, object]] = []
    a_goal = _inspection_goal(
        task_id="t1-inspection-a",
        device_id=DEVICE_A,
        first=(10.2, 5.0),
        second=(10.4, 5.0),
        behavior_tree_url=tree_a,
    )
    a_handle = await client.send_goal(a_goal, feedback=_collector(a_feedback), timeout=3.0)
    _require(a_handle.accepted, "concurrent A root was not accepted")
    a_result_task = asyncio.create_task(a_handle.result(timeout=20.0))
    entered_a = await _wait_entered(
        control_dir,
        task_id="t1-inspection-a",
        device_id=DEVICE_A,
    )
    steps.append("a-entered-gated-child")

    b_goal = _inspection_goal(
        task_id="inspection-task-b",
        device_id=DEVICE_B,
        first=(10.35, 10.0),
        second=(10.75, 10.0),
        behavior_tree_url=tree_b,
    )
    b_handle = await client.send_goal(b_goal, feedback=_collector(b_feedback), timeout=3.0)
    _require(b_handle.accepted, "concurrent B root was not accepted")
    _require(a_handle.goal_id != b_handle.goal_id, "concurrent roots reused one Goal ID")
    await _wait_entered(
        control_dir,
        task_id="inspection-task-b",
        device_id=DEVICE_B,
    )
    steps.append("b-entered-first-leg")

    cancel_reply = await a_handle.cancel(timeout=3.0)
    _require(
        cancel_reply.decision == action_pb2.CANCEL_DECISION_ACCEPTED,
        "concurrent A cancel was not accepted",
    )
    steps.append("a-cancel-accepted-while-b-running")

    b_outcome = await b_handle.result(timeout=20.0)
    b_record = _inspection_record(
        task_id="inspection-task-b",
        handle=b_handle,
        outcome=b_outcome,
        feedback=b_feedback,
    )
    _require(b_record["status"] == "SUCCEEDED", "B did not complete while A cleanup waited")
    _require(
        not a_result_task.done(),
        "gated A unexpectedly terminated before its cleanup barrier was released",
    )
    steps.append("b-completed-while-a-cleanup-waited")

    _release_gated_operation(control_dir, entered_a)
    a_outcome = await asyncio.wait_for(a_result_task, timeout=20.0)
    a_record = _inspection_record(
        task_id="t1-inspection-a",
        handle=a_handle,
        outcome=a_outcome,
        feedback=a_feedback,
    )
    _require(a_record["status"] == "CANCELED", "A did not finish as CANCELED")
    steps.append("a-released-and-canceled")
    return {
        "a": a_record,
        "b": b_record,
        "steps": steps,
    }


async def _run_conflict_and_atomic(
    client: InspectionClient,
    navigation: NavClient,
    *,
    control_dir: Path,
    tree_url: str = "",
) -> dict[str, object]:
    steps: list[str] = []
    atomic_goal = _navigation_goal(
        task_id="t1-inspection-atomic",
        device_id=DEVICE_A,
        target=(10.05, 5.0),
    )
    atomic_handle = await navigation.send_goal(atomic_goal, timeout=3.0)
    _require(atomic_handle.accepted, "ordinary atomic navigation was not accepted")
    atomic_result_task = asyncio.create_task(atomic_handle.result(timeout=20.0))
    entered_atomic = await _wait_entered(
        control_dir,
        task_id="t1-inspection-atomic",
        device_id=DEVICE_A,
    )
    steps.append("ordinary-atomic-claimed-device")

    feedback: list[dict[str, object]] = []
    conflict_goal = _inspection_goal(
        task_id="inspection-conflict",
        device_id=DEVICE_A,
        first=(10.2, 5.0),
        second=(10.4, 5.0),
        behavior_tree_url=tree_url,
    )
    conflict_handle = await client.send_goal(
        conflict_goal,
        feedback=_collector(feedback),
        timeout=3.0,
    )
    _require(conflict_handle.accepted, "device-conflict inspection root was not accepted")
    conflict_outcome = await conflict_handle.result(timeout=20.0)
    conflict_record = _inspection_record(
        task_id="inspection-conflict",
        handle=conflict_handle,
        outcome=conflict_outcome,
        feedback=feedback,
    )
    _require(conflict_record["status"] == "ABORTED", "device conflict did not fail the root")
    conflict_result = conflict_record["result"]
    _require(isinstance(conflict_result, dict), "device conflict returned no explicit result")
    typed_conflict = cast(dict[str, object], conflict_result)
    _require(typed_conflict["completed"] is False, "device conflict was marked completed")
    _require(
        typed_conflict["error_reason"] == "NAVIGATION_FAILED",
        "device conflict did not retain the bounded business failure marker",
    )
    _require(
        "inspection-conflict"
        not in {task_id for task_id in _entered_task_ids(control_dir).values()},
        "conflicting inspection reached the Mock navigation handler",
    )
    steps.append("inspection-conflict-aborted-without-dispatch")

    _release_gated_operation(control_dir, entered_atomic)
    atomic_outcome = await asyncio.wait_for(atomic_result_task, timeout=20.0)
    atomic_record = _navigation_record(
        task_id="t1-inspection-atomic",
        handle=atomic_handle,
        outcome=atomic_outcome,
    )
    _require(atomic_record["status"] == "SUCCEEDED", "ordinary atomic path regressed")
    steps.append("ordinary-atomic-completed-after-release")
    return {
        "atomic": atomic_record,
        "conflict": conflict_record,
        "steps": steps,
    }


async def _wait_until_matching(client: InspectionClient, navigation: NavClient) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 15.0
    while not client.is_matching or not navigation.is_matching:
        if loop.time() >= deadline:
            raise TimeoutError("inspection or navigation Action endpoints did not become visible")
        await asyncio.sleep(0.01)


async def _run(
    endpoint: str,
    control_dir: Path,
    report_path: Path,
    *,
    tree_a: str = "",
    tree_b: str = "",
) -> None:
    session = await open_session(client_session_config(endpoint))
    try:
        async with Node("inspection-client", session) as node:
            client = node.create_action_client(INSPECTION_EXECUTE_UID, INSPECTION_EXECUTE_SPEC)
            navigation = node.create_action_client(NAVIGATION_UID, NAVIGATE_SPEC)
            await _wait_until_matching(client, navigation)
            happy = await _run_happy(client)
            concurrent = await _run_concurrent(
                client,
                control_dir=control_dir,
                tree_a=tree_a,
                tree_b=tree_b,
            )
            conflict = await _run_conflict_and_atomic(
                client,
                navigation,
                control_dir=control_dir,
                tree_url=tree_a,
            )
            _atomic_write_json(
                report_path,
                {
                    "concurrent": concurrent,
                    "conflict": conflict,
                    "happy": happy,
                    "pid": os.getpid(),
                    "versions": {
                        "command-platform-behavior-tree": version("command-platform-behavior-tree"),
                        "command-platform-inspection-contracts": version(
                            "command-platform-inspection-contracts"
                        ),
                        "command-platform-inspection-server": version(
                            "command-platform-inspection-server"
                        ),
                        "command-platform-sdk": version("command-platform-sdk"),
                    },
                },
            )
    finally:
        if not session.is_closed():  # pyright: ignore[reportUnknownMemberType]
            session.close()  # pyright: ignore[reportUnknownMemberType]


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--control-dir", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--tree-a", default="")
    parser.add_argument("--tree-b", default="")
    return parser.parse_args()


def main() -> None:
    """Run the inspection client scenarios and publish one JSON report."""
    args = _parse_args()
    asyncio.run(
        _run(
            str(args.endpoint),
            cast(Path, args.control_dir),
            cast(Path, args.report),
            tree_a=cast(str, args.tree_a),
            tree_b=cast(str, args.tree_b),
        )
    )


if __name__ == "__main__":
    main()
