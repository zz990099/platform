"""Independent SDK probe process for P5-06 multi-process acceptance."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from collections.abc import Awaitable, Callable
from importlib.metadata import version
from pathlib import Path
from typing import Any, Literal, cast

import zenoh

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from command_platform.builtin_tasks.v1 import move_to_pb2
from command_platform.common.v1 import geometry_pb2
from command_platform.devices.v1 import navigation_pb2
from command_platform.resources.v1 import resource_pb2
from command_platform.resources.v1.bindings import (
    RESOURCE_SERVICE_BINDINGS,
    validate_get_resource_response,
)
from command_platform.tasks.v1 import task_control_pb2, task_pb2
from command_platform.tasks.v1.bindings import TASK_CONTROL_SERVICE_BINDINGS
from command_platform_sdk import (
    Node,
    ServiceClient,
    ServiceRejectedError,
    open_session,
)
from tests.support.task_control_scenarios import (
    BASE_X,
    DEVICE_A,
    DEVICE_A_FRAME,
    DEVICE_A_Y,
    DEVICE_B,
    DEVICE_B_FRAME,
    DEVICE_B_Y,
    FILE_A511_READY,
    FILE_A511_SIGNALED,
    FILE_CLOCK_REQUEST,
    SITE_ID,
    STAGE_DM_AFTER_ENQUEUE,
    STAGE_DM_BEFORE_ENQUEUE,
    STAGE_DM_BEFORE_RESULT_REPLY,
    STAGE_DM_ENQUEUED,
    STAGE_DM_STOP_CONFIRM,
    STAGE_DM_STOP_UNKNOWN,
    STAGE_TC_AFTER_SEND,
    STAGE_TC_BEFORE_CANCEL_SEND,
    STAGE_TC_BEFORE_SEND,
    STAGE_TC_CANCEL_REPLY,
    STAGE_TC_CLOSED,
    STAGE_TC_DROPPED_TERMINAL,
    STAGE_TC_RESULT_TIMEOUT,
    STAGE_TC_STOP_ACCEPTING,
    STAGE_TC_SUBMIT_ACCEPTED,
    TAG_AFTER_ACCEPT_CANCEL,
    TAG_AFTER_ENQUEUE,
    TAG_BEFORE_ENQUEUE,
    TAG_CAPACITY_A,
    TAG_CAPACITY_B,
    TAG_CAPACITY_C,
    TAG_CLOSE_ACTIVE,
    TAG_DROP_TERMINAL_EVENT,
    TAG_LATE_CANCEL_REPLY,
    TAG_NORMAL,
    TAG_REJECT_AFTER_SEND,
    TAG_RESULT_TIMEOUT_CANCELING,
    TAG_RESULT_TIMEOUT_RUNNING,
    TAG_SHARED,
    TAG_STOP_GATE,
    TAG_STOP_UNKNOWN,
    TAG_SUBMIT_UNKNOWN,
    reach_file,
    release_file,
    speed_for_tag,
)

type Scenario = Literal["main", "faults", "capacity"]

_TERMINAL_STATUSES = frozenset(
    {
        int(task_pb2.TASK_STATUS_SUCCEEDED),
        int(task_pb2.TASK_STATUS_FAILED),
        int(task_pb2.TASK_STATUS_CANCELED),
        int(task_pb2.TASK_STATUS_UNKNOWN),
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
_RESOURCE_STATUS_NAMES = {
    int(resource_pb2.GetResponse.STATUS_UNSPECIFIED): "UNSPECIFIED",
    int(resource_pb2.GetResponse.STATUS_FREE): "FREE",
    int(resource_pb2.GetResponse.STATUS_OCCUPIED): "OCCUPIED",
    int(resource_pb2.GetResponse.STATUS_GRANTED): "GRANTED",
    int(resource_pb2.GetResponse.STATUS_BUSY): "BUSY",
    int(resource_pb2.GetResponse.STATUS_CLOSED): "CLOSED",
    int(resource_pb2.GetResponse.STATUS_NOT_FOUND): "NOT_FOUND",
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
    if any(
        marker in rendered
        for marker in ("BEGIN PRIVATE KEY", "BEGIN RSA PRIVATE KEY", "connect_private_key")
    ):
        raise AssertionError("probe report contains a private-key marker")
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(rendered, encoding="utf-8")
    temporary.replace(path)


async def _wait_for_file(path: Path, *, timeout: float = 30.0) -> dict[str, object]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not path.is_file():
        if loop.time() >= deadline:
            raise TimeoutError(f"timed out waiting for barrier {path.name}")
        await asyncio.sleep(0.01)
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise AssertionError(f"barrier payload {path.name} is not a JSON object")
    return cast(dict[str, object], raw)


async def _wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float,
    message: str,
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise TimeoutError(message)
        await asyncio.sleep(0.01)


def _status(info: task_pb2.TaskInfo) -> str:
    return _STATUS_NAMES.get(int(info.summary.status), f"UNKNOWN_{int(info.summary.status)}")


def _resource_status(response: resource_pb2.GetResponse) -> str:
    return _RESOURCE_STATUS_NAMES.get(
        int(response.status),
        f"UNKNOWN_{int(response.status)}",
    )


class _Probe:
    def __init__(self, node: Node, *, control_dir: Path) -> None:
        self._node = node
        self._control_dir = control_dir
        bindings = TASK_CONTROL_SERVICE_BINDINGS
        self._submit: ServiceClient[
            task_control_pb2.SubmitTaskRequest,
            task_control_pb2.SubmitTaskResponse,
        ] = node.create_client(bindings.submit.uid, bindings.submit.spec)
        self._get: ServiceClient[
            task_control_pb2.GetTaskRequest,
            task_control_pb2.GetTaskResponse,
        ] = node.create_client(bindings.get.uid, bindings.get.spec)
        self._list: ServiceClient[
            task_control_pb2.ListTasksRequest,
            task_control_pb2.ListTasksResponse,
        ] = node.create_client(bindings.list.uid, bindings.list.spec)
        self._cancel: ServiceClient[
            task_control_pb2.CancelTaskRequest,
            task_control_pb2.CancelTaskResponse,
        ] = node.create_client(bindings.cancel.uid, bindings.cancel.spec)
        self._list_types: ServiceClient[
            task_control_pb2.ListTaskTypesRequest,
            task_control_pb2.ListTaskTypesResponse,
        ] = node.create_client(bindings.list_types.uid, bindings.list_types.spec)
        resources = RESOURCE_SERVICE_BINDINGS
        self._resource_get: ServiceClient[
            resource_pb2.GetRequest,
            resource_pb2.GetResponse,
        ] = node.create_client(resources.get.uid, resources.get.spec)
        self._events: list[dict[str, object]] = []
        self._steps: list[dict[str, object]] = []
        self._subscription = node.create_subscription(
            bindings.state_uid,
            task_pb2.TaskSummary,
            self._on_state,
        )

    def _on_state(self, summary: task_pb2.TaskSummary) -> None:
        self._events.append(
            {
                "sequence": len(self._events) + 1,
                "time": time.monotonic(),
                "task_id": summary.task_id,
                "status": _STATUS_NAMES.get(
                    int(summary.status),
                    f"UNKNOWN_{int(summary.status)}",
                ),
                "revision": int(summary.revision),
                "reason": summary.reason,
            }
        )

    def _record_step(self, name: str, **details: object) -> dict[str, object]:
        entry: dict[str, object] = {
            "sequence": len(self._steps) + 1,
            "time": time.monotonic(),
            "name": name,
            **details,
        }
        self._steps.append(entry)
        return entry

    async def wait_ready(self) -> None:
        await _wait_until(
            lambda: all(
                client.is_matching
                for client in (
                    self._submit,
                    self._get,
                    self._list,
                    self._cancel,
                    self._list_types,
                    self._resource_get,
                )
            ),
            timeout=15.0,
            message="probe clients did not become matching",
        )
        await self._list_types.call(task_control_pb2.ListTaskTypesRequest(), timeout=5.0)

    async def _release(self, stage: str, tag: int, **details: object) -> None:
        payload: dict[str, object] = {
            "stage": stage,
            "tag": tag,
            "pid": os.getpid(),
            "time": time.monotonic(),
            **details,
        }
        _atomic_write_json(release_file(self._control_dir, stage, tag), payload)

    async def _wait_reach(
        self, stage: str, tag: int, *, timeout: float = 30.0
    ) -> dict[str, object]:
        return await _wait_for_file(
            reach_file(self._control_dir, stage, tag),
            timeout=timeout,
        )

    def _move_request(
        self,
        request_id: str,
        *,
        task_type: str = "move_to",
        device_id: str = DEVICE_A,
        distance: float = 0.05,
        tag: int = TAG_NORMAL,
        include_target: bool = True,
    ) -> task_control_pb2.SubmitTaskRequest:
        frame_id = DEVICE_A_FRAME if device_id == DEVICE_A else DEVICE_B_FRAME
        y_value = DEVICE_A_Y if device_id == DEVICE_A else DEVICE_B_Y
        params = move_to_pb2.MoveToParams(
            device_id=device_id,
            speed_mps=speed_for_tag(tag),
        )
        if include_target:
            params.target.CopyFrom(
                geometry_pb2.Position(
                    local=geometry_pb2.LocalPosition(
                        frame_id=frame_id,
                        x=BASE_X + distance,
                        y=y_value,
                        z=0.0,
                    )
                )
            )
        request = task_control_pb2.SubmitTaskRequest(
            request_id=request_id,
            task_type=task_type,
        )
        request.params.Pack(params)
        return request

    async def _submit_request(
        self,
        request: task_control_pb2.SubmitTaskRequest,
    ) -> task_pb2.TaskInfo:
        response = await self._submit.call(request, timeout=5.0)
        return response.task

    async def _get_task(
        self,
        task_id: str,
        *,
        refresh_result: bool = False,
    ) -> task_pb2.TaskInfo:
        response = await self._get.call(
            task_control_pb2.GetTaskRequest(
                task_id=task_id,
                refresh_result=refresh_result,
            ),
            timeout=5.0,
        )
        return response.task

    async def _cancel_task(self, task_id: str) -> task_pb2.TaskInfo:
        response = await self._cancel.call(
            task_control_pb2.CancelTaskRequest(task_id=task_id),
            timeout=5.0,
        )
        return response.task

    async def _list_tasks(
        self,
        *,
        status: int | None = None,
        task_type: str | None = None,
        limit: int = 0,
    ) -> list[task_pb2.TaskSummary]:
        request = task_control_pb2.ListTasksRequest(limit=limit)
        if status is not None:
            request.status = cast(Any, status)
        if task_type is not None:
            request.task_type = task_type
        response = await self._list.call(request, timeout=5.0)
        return list(response.tasks)

    async def _wait_status(
        self,
        task_id: str,
        expected: str,
        *,
        reason: str | None = None,
        timeout: float = 15.0,
    ) -> task_pb2.TaskInfo:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            info = await self._get_task(task_id)
            if _status(info) == expected and (reason is None or info.summary.reason == reason):
                return info
            if loop.time() >= deadline:
                raise TimeoutError(
                    f"task {task_id} did not reach {expected}/{reason}; "
                    f"last={_status(info)}/{info.summary.reason}"
                )
            await asyncio.sleep(0.01)

    async def _wait_terminal(
        self,
        task_id: str,
        *,
        timeout: float = 20.0,
    ) -> task_pb2.TaskInfo:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            info = await self._get_task(task_id)
            if int(info.summary.status) in _TERMINAL_STATUSES:
                return info
            if loop.time() >= deadline:
                raise TimeoutError(
                    f"task {task_id} did not become terminal; "
                    f"last={_status(info)}/{info.summary.reason}"
                )
            await asyncio.sleep(0.01)

    async def _expect_rejected(
        self,
        awaitable: Awaitable[Any],
        expected_reason: str,
    ) -> dict[str, object]:
        try:
            await awaitable
        except ServiceRejectedError as exc:
            if exc.reason != expected_reason:
                raise AssertionError(
                    f"expected rejection {expected_reason!r}, got {exc.reason!r}: {exc}"
                ) from exc
            return {
                "code": int(exc.code),
                "reason": exc.reason,
                "message": str(exc),
            }
        raise AssertionError(f"expected ServiceRejectedError({expected_reason!r})")

    async def _resource_state(self, device_id: str) -> dict[str, object]:
        response = await self._resource_get.call(
            resource_pb2.GetRequest(
                resource=resource_pb2.ResourceKey(
                    site_id=SITE_ID,
                    resource_id=device_id,
                )
            ),
            timeout=5.0,
        )
        validated = validate_get_resource_response(response)
        state: dict[str, object] = {"status": _resource_status(validated)}
        if validated.HasField("owner_task_id"):
            state["owner_task_id"] = validated.owner_task_id
        if validated.HasField("ref_count"):
            state["ref_count"] = int(validated.ref_count)
        return state

    async def _wait_resource_status(
        self,
        device_id: str,
        expected: str,
        *,
        timeout: float = 15.0,
    ) -> dict[str, object]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            snapshot = await self._resource_state(device_id)
            if snapshot.get("status") == expected:
                return snapshot
            if loop.time() >= deadline:
                raise TimeoutError(
                    f"{device_id} did not reach resource status {expected}: {snapshot!r}"
                )
            await asyncio.sleep(0.01)

    async def _events_for(
        self,
        task_id: str,
        *,
        predicate: Callable[[dict[str, object]], bool] | None = None,
        timeout: float = 10.0,
    ) -> list[dict[str, object]]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            matching = [
                event
                for event in self._events
                if event.get("task_id") == task_id and (predicate is None or predicate(event))
            ]
            if matching:
                return matching
            if loop.time() >= deadline:
                raise TimeoutError(f"no matching live event for task {task_id}")
            await asyncio.sleep(0.01)

    async def _advance_clock(self, sequence: int, value: float) -> dict[str, object]:
        _atomic_write_json(
            self._control_dir / FILE_CLOCK_REQUEST,
            {"sequence": sequence, "value": value},
        )
        return await _wait_for_file(self._control_dir / f"clock-ack-{sequence}.json")

    @staticmethod
    def _result_details(info: task_pb2.TaskInfo) -> dict[str, object]:
        details: dict[str, object] = {
            "has_result": info.HasField("result"),
            "has_feedback": info.summary.HasField("feedback"),
        }
        if info.HasField("result"):
            details["result_type"] = info.result.TypeName()
            decoded = navigation_pb2.NavigateResult()
            if info.result.Unpack(decoded):
                details["remaining_distance_m"] = decoded.remaining_distance_m
                if decoded.HasField("final_position"):
                    details["final_x"] = decoded.final_position.local.x
        return details

    async def _release_before_enqueue(self, request_id: str) -> None:
        del request_id

    async def _run_a5_01(self) -> dict[str, object]:
        request = self._move_request(
            "a5-01-move",
            device_id=DEVICE_A,
            distance=0.05,
            tag=TAG_AFTER_ENQUEUE,
        )
        submitted = await self._submit_request(request)
        task_id = submitted.summary.task_id
        self._record_step("a5-01-submitted", task_id=task_id)
        await self._wait_reach(STAGE_DM_AFTER_ENQUEUE, TAG_AFTER_ENQUEUE)
        await self._wait_status(task_id, "RUNNING")
        running_events = await self._events_for(
            task_id,
            predicate=lambda event: event.get("status") == "RUNNING",
        )
        occupancy = await self._resource_state(DEVICE_A)
        if (
            occupancy.get("status") != "OCCUPIED"
            or occupancy.get("owner_task_id") != task_id
            or occupancy.get("ref_count") != 1
        ):
            raise AssertionError(f"enqueued task did not own the device: {occupancy!r}")
        await self._release(STAGE_DM_AFTER_ENQUEUE, TAG_AFTER_ENQUEUE)
        self._record_step("a5-01-enqueue-released", task_id=task_id)
        terminal = await self._wait_terminal(task_id)
        if _status(terminal) != "SUCCEEDED":
            raise AssertionError(f"a5-01 did not succeed: {_status(terminal)}")
        result_details = self._result_details(terminal)
        if (
            not result_details["has_result"]
            or result_details.get("result_type") != "command_platform.devices.v1.NavigateResult"
            or result_details.get("remaining_distance_m") != 0.0
        ):
            raise AssertionError(f"a5-01 result mismatch: {result_details!r}")
        await self._wait_resource_status(DEVICE_A, "FREE")
        return {
            "task_id": task_id,
            "status": _status(terminal),
            "revision": int(terminal.summary.revision),
            "result": result_details,
            "running_event_revisions": [event["revision"] for event in running_events],
            "occupancy_after_enqueue": occupancy,
        }

    async def _run_a5_02(self) -> dict[str, object]:
        request = self._move_request(
            "a5-02-idem",
            device_id=DEVICE_A,
            distance=0.05,
            tag=TAG_NORMAL,
        )
        first_task = asyncio.create_task(self._submit_request(request))
        second_task = asyncio.create_task(self._submit_request(request))
        first, second = await asyncio.gather(first_task, second_task)
        task_id = second.summary.task_id
        if first.summary.task_id != task_id:
            raise AssertionError("concurrent same-key submit created two tasks")
        terminal = await self._wait_terminal(task_id)
        if _status(terminal) != "SUCCEEDED":
            raise AssertionError(f"a5-02 task did not succeed: {_status(terminal)}")
        replayed = await self._submit_request(request)
        if (
            replayed.summary.task_id != task_id
            or replayed.summary.revision != terminal.summary.revision
        ):
            raise AssertionError("terminal replay changed the original task")
        await self._wait_resource_status(DEVICE_A, "FREE")
        return {
            "task_id": task_id,
            "first_response_task_id": first.summary.task_id,
            "second_response_task_id": second.summary.task_id,
            "replay_task_id": replayed.summary.task_id,
            "status": _status(terminal),
        }

    async def _run_a5_03(self) -> dict[str, object]:
        request = self._move_request(
            "a5-03-conflict",
            device_id=DEVICE_A,
            distance=0.05,
            tag=TAG_NORMAL,
        )
        original = await self._submit_request(request)
        task_id = original.summary.task_id
        changed = self._move_request(
            "a5-03-conflict",
            device_id=DEVICE_A,
            distance=0.08,
            tag=TAG_NORMAL,
        )
        changed_type = self._move_request(
            "a5-03-conflict",
            task_type="shared_move",
            device_id=DEVICE_A,
            distance=0.05,
            tag=TAG_NORMAL,
        )
        invalid_missing = task_control_pb2.SubmitTaskRequest(
            request_id="a5-03-missing",
            task_type="move_to",
        )
        wrong_any = task_control_pb2.SubmitTaskRequest(
            request_id="a5-03-wrong-any",
            task_type="move_to",
        )
        wrong_any.params.Pack(
            geometry_pb2.Position(
                local=geometry_pb2.LocalPosition(frame_id="map2", x=1.0, y=1.0, z=0.0)
            )
        )
        missing_target = self._move_request(
            "a5-03-no-target",
            device_id=DEVICE_A,
            include_target=False,
            tag=TAG_NORMAL,
        )
        unknown_type = self._move_request(
            "a5-03-unknown-type",
            task_type="missing_type",
            device_id=DEVICE_A,
            tag=TAG_NORMAL,
        )
        reasons = {
            "changed_params": await self._expect_rejected(
                self._submit.call(changed, timeout=5.0),
                "REQUEST_CONFLICT",
            ),
            "changed_type": await self._expect_rejected(
                self._submit.call(changed_type, timeout=5.0),
                "REQUEST_CONFLICT",
            ),
            "missing_params": await self._expect_rejected(
                self._submit.call(invalid_missing, timeout=5.0),
                "INVALID_TASK_PARAMS",
            ),
            "wrong_any": await self._expect_rejected(
                self._submit.call(wrong_any, timeout=5.0),
                "INVALID_TASK_PARAMS",
            ),
            "missing_target": await self._expect_rejected(
                self._submit.call(missing_target, timeout=5.0),
                "INVALID_TASK_PARAMS",
            ),
            "unknown_type": await self._expect_rejected(
                self._submit.call(unknown_type, timeout=5.0),
                "UNKNOWN_TASK_TYPE",
            ),
        }
        current = await self._get_task(task_id)
        if current.params != original.params:
            raise AssertionError("conflict attempts changed original task params")
        terminal = await self._wait_terminal(task_id)
        if _status(terminal) != "SUCCEEDED":
            raise AssertionError(f"a5-03 original task failed: {_status(terminal)}")
        await self._wait_resource_status(DEVICE_A, "FREE")
        return {
            "task_id": task_id,
            "rejections": reasons,
            "params_unchanged": current.params == original.params,
            "status": _status(terminal),
        }

    async def _run_a5_04(self) -> dict[str, object]:
        t1 = await self._submit_request(
            self._move_request(
                "a5-04-hold-a",
                device_id=DEVICE_A,
                distance=0.05,
                tag=TAG_BEFORE_ENQUEUE,
            )
        )
        t1_id = t1.summary.task_id
        await self._wait_reach(STAGE_DM_BEFORE_ENQUEUE, TAG_BEFORE_ENQUEUE)
        occupied = await self._resource_state(DEVICE_A)
        if (
            occupied.get("status") != "OCCUPIED"
            or occupied.get("owner_task_id") != t1_id
            or occupied.get("ref_count") != 1
        ):
            raise AssertionError(f"T1 did not own UAV-001 before enqueue: {occupied!r}")

        t2 = await self._submit_request(
            self._move_request(
                "a5-04-busy-a",
                device_id=DEVICE_A,
                distance=0.05,
                tag=TAG_NORMAL,
            )
        )
        t2_terminal = await self._wait_terminal(t2.summary.task_id)
        if _status(t2_terminal) != "FAILED" or t2_terminal.summary.reason != "DEVICE_BUSY":
            raise AssertionError(f"T2 did not fail DEVICE_BUSY: {t2_terminal}")
        still_held = await self._resource_state(DEVICE_A)
        if still_held != occupied:
            raise AssertionError(f"T2 changed T1 occupancy: {still_held!r}")

        t3 = await self._submit_request(
            self._move_request(
                "a5-04-device-b",
                device_id=DEVICE_B,
                distance=0.05,
                tag=TAG_NORMAL,
            )
        )
        t3_terminal = await self._wait_terminal(t3.summary.task_id)
        if _status(t3_terminal) != "SUCCEEDED":
            raise AssertionError(f"T3 on UAV-002 failed: {t3_terminal}")
        await self._wait_resource_status(DEVICE_B, "FREE")
        await self._release(STAGE_DM_BEFORE_ENQUEUE, TAG_BEFORE_ENQUEUE)
        t1_terminal = await self._wait_terminal(t1_id)
        if _status(t1_terminal) != "SUCCEEDED":
            raise AssertionError(f"T1 did not succeed after release: {t1_terminal}")
        await self._wait_resource_status(DEVICE_A, "FREE")
        return {
            "t1_id": t1_id,
            "t2_id": t2.summary.task_id,
            "t3_id": t3.summary.task_id,
            "t2_status": _status(t2_terminal),
            "t2_reason": t2_terminal.summary.reason,
            "t3_status": _status(t3_terminal),
            "t1_status": _status(t1_terminal),
            "occupancy_before_release": occupied,
        }

    async def _run_a5_05(self) -> dict[str, object]:
        accepted_request = self._move_request(
            "a5-05-accept-cancel",
            device_id=DEVICE_A,
            distance=2.0,
            tag=TAG_AFTER_ACCEPT_CANCEL,
        )
        accepted = await self._submit_request(accepted_request)
        accepted_id = accepted.summary.task_id
        await self._wait_reach(STAGE_TC_AFTER_SEND, TAG_AFTER_ACCEPT_CANCEL)
        pending = await self._get_task(accepted_id)
        if _status(pending) != "PENDING":
            raise AssertionError(f"task was not PENDING during after-send gate: {pending}")
        cancelled = await self._cancel_task(accepted_id)
        if _status(cancelled) != "CANCELING":
            raise AssertionError(f"cancel did not enter CANCELING: {cancelled}")
        repeated = await self._cancel_task(accepted_id)
        if repeated.summary.revision != cancelled.summary.revision:
            raise AssertionError("repeated cancel during submit changed revision")
        await self._release(STAGE_TC_AFTER_SEND, TAG_AFTER_ACCEPT_CANCEL)
        accepted_terminal = await self._wait_terminal(accepted_id)
        if _status(accepted_terminal) != "CANCELED":
            raise AssertionError(f"accepted cancel race did not cancel: {accepted_terminal}")
        await self._wait_reach(STAGE_TC_CANCEL_REPLY, TAG_AFTER_ACCEPT_CANCEL)
        await self._wait_resource_status(DEVICE_A, "FREE")

        rejected_request = self._move_request(
            "a5-05-reject-after-send",
            task_type="reject_move",
            device_id=DEVICE_A,
            distance=0.05,
            tag=TAG_REJECT_AFTER_SEND,
        )
        rejected = await self._submit_request(rejected_request)
        rejected_id = rejected.summary.task_id
        await self._wait_reach(STAGE_TC_AFTER_SEND, TAG_REJECT_AFTER_SEND)
        rejected_pending = await self._get_task(rejected_id)
        if _status(rejected_pending) != "PENDING":
            raise AssertionError("rejected task was not PENDING before release")
        await self._cancel_task(rejected_id)
        await self._release(STAGE_TC_AFTER_SEND, TAG_REJECT_AFTER_SEND)
        rejected_terminal = await self._wait_terminal(rejected_id)
        if _status(rejected_terminal) != "FAILED" or rejected_terminal.summary.reason != "REJECTED":
            raise AssertionError(
                f"rejected submit did not map to FAILED/REJECTED: {rejected_terminal}"
            )
        return {
            "accepted_task_id": accepted_id,
            "accepted_status": _status(accepted_terminal),
            "rejected_task_id": rejected_id,
            "rejected_status": _status(rejected_terminal),
            "rejected_reason": rejected_terminal.summary.reason,
        }

    async def _run_a5_12(self) -> dict[str, object]:
        types = await self._list_types.call(
            task_control_pb2.ListTaskTypesRequest(),
            timeout=5.0,
        )
        by_type = {item.task_type: item for item in types.types}
        expected = {"move_to", "shared_move", "reject_move"}
        if not expected <= set(by_type):
            raise AssertionError(f"missing task types: {sorted(by_type)!r}")
        shared = by_type["shared_move"]
        if (
            shared.params_type != "command_platform.builtin_tasks.v1.MoveToParams"
            or shared.feedback_type != "command_platform.devices.v1.NavigateFeedback"
            or shared.result_type != "command_platform.devices.v1.NavigateResult"
        ):
            raise AssertionError(f"shared_move type metadata mismatch: {shared}")
        submitted = await self._submit_request(
            self._move_request(
                "a5-12-shared",
                task_type="shared_move",
                device_id=DEVICE_B,
                distance=0.05,
                tag=TAG_SHARED,
            )
        )
        task_id = submitted.summary.task_id
        terminal = await self._wait_terminal(task_id)
        if _status(terminal) != "SUCCEEDED":
            raise AssertionError(f"shared_move did not complete: {terminal}")
        result_details = self._result_details(terminal)
        if result_details.get("result_type") != "command_platform.devices.v1.NavigateResult":
            raise AssertionError(f"shared_move result mismatch: {result_details!r}")
        await self._wait_resource_status(DEVICE_B, "FREE")
        return {
            "task_id": task_id,
            "task_types": sorted(by_type),
            "status": _status(terminal),
            "result": result_details,
        }

    async def _run_a5_11(self) -> dict[str, object]:
        request = self._move_request(
            "a5-11-close",
            device_id=DEVICE_B,
            distance=2.0,
            tag=TAG_CLOSE_ACTIVE,
        )
        submitted = await self._submit_request(request)
        task_id = submitted.summary.task_id
        await self._wait_reach(STAGE_TC_BEFORE_SEND, TAG_CLOSE_ACTIVE)
        before_close = await self._get_task(task_id)
        if _status(before_close) != "PENDING":
            raise AssertionError(f"close-active task was not PENDING: {before_close}")
        _atomic_write_json(
            self._control_dir / FILE_A511_READY,
            {"task_id": task_id, "request_id": request.request_id},
        )
        await _wait_for_file(self._control_dir / FILE_A511_SIGNALED)
        await self._wait_reach(STAGE_TC_STOP_ACCEPTING, 0)
        new_request = self._move_request(
            "a5-11-new-while-closing",
            device_id=DEVICE_A,
            distance=0.05,
            tag=TAG_NORMAL,
        )
        rejected = await self._expect_rejected(
            self._submit.call(new_request, timeout=5.0),
            "SERVER_CLOSING",
        )
        replayed = await self._submit_request(request)
        if replayed.summary.task_id != task_id:
            raise AssertionError("closing changed replay identity")
        still_pending = await self._get_task(task_id)
        if _status(still_pending) != "PENDING":
            raise AssertionError("closing auto-canceled the active task")
        canceling = await self._cancel_task(task_id)
        if _status(canceling) != "CANCELING":
            raise AssertionError("manual cancel during close did not enter CANCELING")
        await self._release(STAGE_TC_BEFORE_SEND, TAG_CLOSE_ACTIVE)
        await self._wait_reach(STAGE_TC_CLOSED, 0, timeout=30.0)
        return {
            "task_id": task_id,
            "server_closing": rejected,
            "replay_task_id": replayed.summary.task_id,
            "status_before_cancel": _status(still_pending),
            "status_after_cancel": _status(canceling),
        }

    async def _run_a5_06(self) -> dict[str, object]:
        stop_request = self._move_request(
            "a5-06-stop-gate",
            device_id=DEVICE_A,
            distance=2.0,
            tag=TAG_STOP_GATE,
        )
        stop_task = await self._submit_request(stop_request)
        stop_id = stop_task.summary.task_id
        await self._wait_reach(STAGE_DM_ENQUEUED, TAG_STOP_GATE)
        await self._wait_status(stop_id, "RUNNING")
        cancelling = await self._cancel_task(stop_id)
        if _status(cancelling) != "CANCELING":
            raise AssertionError("stop-gate cancel did not enter CANCELING")
        await self._wait_reach(STAGE_DM_STOP_CONFIRM, TAG_STOP_GATE)
        repeated = await self._cancel_task(stop_id)
        if _status(repeated) != "CANCELING":
            raise AssertionError("repeated cancel left CANCELING")
        held_resource = await self._resource_state(DEVICE_A)
        if held_resource.get("status") != "OCCUPIED":
            raise AssertionError(f"stop-unconfirmed operation lost its claim: {held_resource!r}")
        await self._release(STAGE_DM_STOP_CONFIRM, TAG_STOP_GATE)
        stop_terminal = await self._wait_terminal(stop_id)
        if _status(stop_terminal) != "CANCELED":
            raise AssertionError(f"stop-gate did not cancel: {stop_terminal}")
        await self._wait_reach(STAGE_TC_CANCEL_REPLY, TAG_STOP_GATE)
        await self._wait_resource_status(DEVICE_A, "FREE")

        late_request = self._move_request(
            "a5-06-late-cancel",
            device_id=DEVICE_A,
            distance=0.05,
            tag=TAG_LATE_CANCEL_REPLY,
        )
        late_task = await self._submit_request(late_request)
        late_id = late_task.summary.task_id
        await self._wait_reach(STAGE_DM_AFTER_ENQUEUE, TAG_LATE_CANCEL_REPLY)
        await self._cancel_task(late_id)
        await self._wait_reach(STAGE_TC_BEFORE_CANCEL_SEND, TAG_LATE_CANCEL_REPLY)
        await self._release(STAGE_DM_AFTER_ENQUEUE, TAG_LATE_CANCEL_REPLY)
        late_terminal = await self._wait_terminal(late_id)
        if _status(late_terminal) != "SUCCEEDED":
            raise AssertionError(f"natural completion did not win: {late_terminal}")
        terminal_revision = int(late_terminal.summary.revision)
        await self._cancel_task(late_id)
        await self._release(STAGE_TC_BEFORE_CANCEL_SEND, TAG_LATE_CANCEL_REPLY)
        cancel_reply = await self._wait_reach(
            STAGE_TC_CANCEL_REPLY,
            TAG_LATE_CANCEL_REPLY,
        )
        unchanged = await self._get_task(late_id)
        if (
            _status(unchanged) != "SUCCEEDED"
            or int(unchanged.summary.revision) != terminal_revision
        ):
            raise AssertionError(f"late cancel reply overwrote terminal: {unchanged}")
        await self._wait_resource_status(DEVICE_A, "FREE")
        return {
            "stop_gate_task_id": stop_id,
            "stop_gate_status": _status(stop_terminal),
            "stop_gate_revision_after_first_cancel": int(cancelling.summary.revision),
            "stop_gate_revision_after_repeat": int(repeated.summary.revision),
            "stop_gate_claim_held_while_unconfirmed": held_resource,
            "late_cancel_task_id": late_id,
            "late_cancel_status": _status(unchanged),
            "late_cancel_reply": cancel_reply,
            "late_cancel_revision": terminal_revision,
        }

    async def _run_a5_07(self) -> tuple[dict[str, object], str]:
        request = self._move_request(
            "a5-07-submit-unknown",
            device_id=DEVICE_A,
            distance=0.05,
            tag=TAG_SUBMIT_UNKNOWN,
        )
        submitted = await self._submit_request(request)
        task_id = submitted.summary.task_id
        await self._wait_reach(STAGE_TC_SUBMIT_ACCEPTED, TAG_SUBMIT_UNKNOWN)
        unknown = await self._wait_status(task_id, "UNKNOWN", reason="SUBMISSION_UNKNOWN")
        revision = int(unknown.summary.revision)
        if unknown.summary.HasField("finished_at"):
            raise AssertionError("SUBMISSION_UNKNOWN set finished_at")
        replay = await self._submit_request(request)
        if replay.summary.task_id != task_id or int(replay.summary.revision) != revision:
            raise AssertionError("SUBMISSION_UNKNOWN replay changed record")
        refreshed = await self._get_task(task_id, refresh_result=True)
        if int(refreshed.summary.revision) != revision:
            raise AssertionError("refresh changed SUBMISSION_UNKNOWN revision")
        cancelled = await self._cancel_task(task_id)
        if int(cancelled.summary.revision) != revision:
            raise AssertionError("cancel changed SUBMISSION_UNKNOWN revision")
        await self._wait_resource_status(DEVICE_A, "FREE")
        return {
            "task_id": task_id,
            "status": _status(unknown),
            "reason": unknown.summary.reason,
            "revision": revision,
            "has_finished_at": unknown.summary.HasField("finished_at"),
            "resource_finished_despite_unknown": "FREE",
        }, task_id

    async def _run_a5_08(self) -> dict[str, object]:
        running_request = self._move_request(
            "a5-08-running-timeout",
            device_id=DEVICE_A,
            distance=0.05,
            tag=TAG_RESULT_TIMEOUT_RUNNING,
        )
        running_task = await self._submit_request(running_request)
        running_id = running_task.summary.task_id
        await self._wait_reach(
            f"{STAGE_TC_RESULT_TIMEOUT}-1",
            TAG_RESULT_TIMEOUT_RUNNING,
        )
        await self._wait_reach(
            STAGE_DM_BEFORE_RESULT_REPLY,
            TAG_RESULT_TIMEOUT_RUNNING,
        )
        timed_out = await self._wait_status(
            running_id,
            "RUNNING",
            reason="RESULT_TIMEOUT",
        )
        revision = int(timed_out.summary.revision)
        await self._get_task(running_id)
        await self._list_tasks(status=task_pb2.TASK_STATUS_RUNNING)
        replayed = await self._submit_request(running_request)
        if int(replayed.summary.revision) != revision:
            raise AssertionError("ordinary operations changed RESULT_TIMEOUT revision")
        refreshed = await asyncio.gather(
            self._get_task(running_id, refresh_result=True),
            self._get_task(running_id, refresh_result=True),
        )
        if any(int(item.summary.revision) != revision for item in refreshed):
            raise AssertionError("concurrent refresh changed active revision")
        await self._release(
            STAGE_DM_BEFORE_RESULT_REPLY,
            TAG_RESULT_TIMEOUT_RUNNING,
        )
        running_terminal = await self._wait_terminal(running_id)
        if _status(running_terminal) != "SUCCEEDED":
            raise AssertionError(f"running refresh did not succeed: {running_terminal}")
        await self._wait_resource_status(DEVICE_A, "FREE")

        canceling_request = self._move_request(
            "a5-08-canceling-timeout",
            device_id=DEVICE_A,
            distance=2.0,
            tag=TAG_RESULT_TIMEOUT_CANCELING,
        )
        canceling_task = await self._submit_request(canceling_request)
        canceling_id = canceling_task.summary.task_id
        await self._wait_reach(STAGE_DM_ENQUEUED, TAG_RESULT_TIMEOUT_CANCELING)
        await self._wait_reach(
            f"{STAGE_TC_RESULT_TIMEOUT}-1",
            TAG_RESULT_TIMEOUT_CANCELING,
        )
        await self._wait_status(
            canceling_id,
            "RUNNING",
            reason="RESULT_TIMEOUT",
        )
        await self._cancel_task(canceling_id)
        await self._wait_reach(STAGE_DM_STOP_CONFIRM, TAG_RESULT_TIMEOUT_CANCELING)
        canceling_status = await self._wait_status(canceling_id, "CANCELING")
        await self._get_task(canceling_id, refresh_result=True)
        await self._wait_reach(
            f"{STAGE_TC_RESULT_TIMEOUT}-2",
            TAG_RESULT_TIMEOUT_CANCELING,
        )
        canceling_timed_out = await self._wait_status(
            canceling_id,
            "CANCELING",
            reason="RESULT_TIMEOUT",
        )
        await self._release(STAGE_DM_STOP_CONFIRM, TAG_RESULT_TIMEOUT_CANCELING)
        await self._wait_resource_status(DEVICE_A, "FREE")
        still_canceling = await self._get_task(canceling_id)
        if (
            _status(still_canceling) != "CANCELING"
            or still_canceling.summary.reason != "RESULT_TIMEOUT"
        ):
            raise AssertionError("result did not remain waiting for explicit refresh")
        await self._get_task(canceling_id, refresh_result=True)
        canceling_terminal = await self._wait_terminal(canceling_id)
        if _status(canceling_terminal) != "CANCELED":
            raise AssertionError(f"canceling refresh did not cancel: {canceling_terminal}")
        await self._wait_reach(STAGE_TC_CANCEL_REPLY, TAG_RESULT_TIMEOUT_CANCELING)
        return {
            "running_task_id": running_id,
            "running_revision_before_refresh": revision,
            "running_refresh_count": 2,
            "running_status": _status(running_terminal),
            "canceling_task_id": canceling_id,
            "canceling_status_after_cancel": _status(canceling_status),
            "canceling_status_after_timeout": _status(canceling_timed_out),
            "canceling_status_before_final_refresh": _status(still_canceling),
            "canceling_status": _status(canceling_terminal),
        }

    async def _run_a5_09(self) -> dict[str, object]:
        request = self._move_request(
            "a5-09-drop-terminal",
            device_id=DEVICE_A,
            distance=0.05,
            tag=TAG_DROP_TERMINAL_EVENT,
        )
        submitted = await self._submit_request(request)
        task_id = submitted.summary.task_id
        await self._wait_reach(STAGE_DM_AFTER_ENQUEUE, TAG_DROP_TERMINAL_EVENT)
        running_events = await self._events_for(
            task_id,
            predicate=lambda event: event.get("status") == "RUNNING",
        )
        await self._release(STAGE_DM_AFTER_ENQUEUE, TAG_DROP_TERMINAL_EVENT)
        await self._wait_reach(STAGE_TC_DROPPED_TERMINAL, TAG_DROP_TERMINAL_EVENT)
        snapshot = await self._wait_terminal(task_id)
        if _status(snapshot) != "SUCCEEDED":
            raise AssertionError(f"a5-09 task failed: {snapshot}")
        snapshot_revision = int(snapshot.summary.revision)
        events = [event for event in self._events if event.get("task_id") == task_id]
        if any(event.get("status") == "SUCCEEDED" for event in events):
            raise AssertionError("terminal event was delivered despite drop injection")
        stale = max(events, key=lambda event: int(cast(int, event["revision"])))
        stale_revision = int(cast(int, stale["revision"]))
        if stale_revision >= snapshot_revision:
            raise AssertionError(
                f"live event revision {stale_revision} was not older than snapshot "
                f"{snapshot_revision}"
            )
        reduced_revision = snapshot_revision
        if stale_revision > reduced_revision:
            reduced_revision = stale_revision
        if reduced_revision != snapshot_revision:
            raise AssertionError("stale event regressed the reduced snapshot")
        await self._wait_resource_status(DEVICE_A, "FREE")
        return {
            "task_id": task_id,
            "snapshot_status": _status(snapshot),
            "snapshot_revision": snapshot_revision,
            "live_event_revisions": [event["revision"] for event in events],
            "running_event_revisions": [event["revision"] for event in running_events],
            "stale_event_revision": stale_revision,
            "reducer_revision": reduced_revision,
            "terminal_event_dropped": True,
        }

    async def _run_stop_unknown(self) -> tuple[dict[str, object], str]:
        request = self._move_request(
            "a5-06-stop-unknown",
            device_id=DEVICE_A,
            distance=2.0,
            tag=TAG_STOP_UNKNOWN,
        )
        submitted = await self._submit_request(request)
        task_id = submitted.summary.task_id
        await self._wait_reach(STAGE_DM_ENQUEUED, TAG_STOP_UNKNOWN)
        await self._wait_status(task_id, "RUNNING")
        await self._wait_reach(STAGE_DM_STOP_UNKNOWN, TAG_STOP_UNKNOWN)
        await self._release(STAGE_DM_STOP_UNKNOWN, TAG_STOP_UNKNOWN)
        terminal = await self._wait_terminal(task_id)
        if _status(terminal) != "FAILED" or terminal.summary.reason != "EXECUTION_ERROR":
            raise AssertionError(f"stop unknown mapping failed: {terminal}")
        occupancy = await self._resource_state(DEVICE_A)
        if (
            occupancy.get("status") != "OCCUPIED"
            or occupancy.get("owner_task_id") != task_id
            or occupancy.get("ref_count") != 1
        ):
            raise AssertionError(f"stop unknown released or changed claim: {occupancy!r}")
        return {
            "task_id": task_id,
            "status": _status(terminal),
            "reason": terminal.summary.reason,
            "occupancy": occupancy,
        }, task_id

    async def _run_capacity(self) -> dict[str, object]:
        request_a = self._move_request(
            "a5-10-a",
            device_id=DEVICE_A,
            distance=2.0,
            tag=TAG_CAPACITY_A,
        )
        task_a = await self._submit_request(request_a)
        a_id = task_a.summary.task_id
        await self._wait_reach(STAGE_TC_BEFORE_SEND, TAG_CAPACITY_A)
        request_b = self._move_request(
            "a5-10-b",
            device_id=DEVICE_B,
            distance=0.05,
            tag=TAG_CAPACITY_B,
        )
        task_b = await self._submit_request(request_b)
        b_id = task_b.summary.task_id
        await self._wait_reach(STAGE_TC_BEFORE_SEND, TAG_CAPACITY_B)
        request_c = self._move_request(
            "a5-10-c",
            device_id=DEVICE_A,
            distance=0.05,
            tag=TAG_CAPACITY_C,
        )
        busy_first = await self._expect_rejected(
            self._submit.call(request_c, timeout=5.0),
            "BUSY",
        )
        replay_a = await self._submit_request(request_a)
        if replay_a.summary.task_id != a_id:
            raise AssertionError("capacity replay created a new task")

        cancelling_a = await self._cancel_task(a_id)
        if _status(cancelling_a) != "CANCELING":
            raise AssertionError("capacity task A did not enter CANCELING")
        await self._release(STAGE_TC_BEFORE_SEND, TAG_CAPACITY_A)
        a_terminal = await self._wait_terminal(a_id)
        if _status(a_terminal) != "CANCELED":
            raise AssertionError(f"capacity task A did not cancel: {a_terminal}")
        await self._wait_reach(STAGE_TC_CANCEL_REPLY, TAG_CAPACITY_A)
        await self._wait_resource_status(DEVICE_A, "FREE")
        busy_retained = await self._expect_rejected(
            self._submit.call(request_c, timeout=5.0),
            "BUSY",
        )

        clock_ack_1 = await self._advance_clock(1, 1100.0)
        retained = await self._list_tasks()
        if [summary.task_id for summary in retained] != [b_id]:
            raise AssertionError(f"active/retained capacity mismatch: {retained!r}")
        expired_a = await self._expect_rejected(
            self._get.call(
                task_control_pb2.GetTaskRequest(task_id=a_id),
                timeout=5.0,
            ),
            "TASK_NOT_FOUND",
        )

        task_c = await self._submit_request(request_c)
        c_id = task_c.summary.task_id
        await self._wait_reach(STAGE_TC_BEFORE_SEND, TAG_CAPACITY_C)
        await self._release(STAGE_TC_BEFORE_SEND, TAG_CAPACITY_B)
        await self._release(STAGE_TC_BEFORE_SEND, TAG_CAPACITY_C)
        b_terminal = await self._wait_terminal(b_id)
        c_terminal = await self._wait_terminal(c_id)
        if _status(b_terminal) != "SUCCEEDED" or _status(c_terminal) != "SUCCEEDED":
            raise AssertionError(
                f"post-expiry tasks failed: B={_status(b_terminal)} C={_status(c_terminal)}"
            )
        await self._wait_resource_status(DEVICE_A, "FREE")
        await self._wait_resource_status(DEVICE_B, "FREE")

        clock_ack_2 = await self._advance_clock(2, 1200.0)
        if await self._list_tasks():
            raise AssertionError("terminal records did not expire after clock advance")
        expired_b = await self._expect_rejected(
            self._get.call(task_control_pb2.GetTaskRequest(task_id=b_id), timeout=5.0),
            "TASK_NOT_FOUND",
        )
        reused_request = self._move_request(
            "a5-10-a",
            device_id=DEVICE_A,
            distance=0.05,
            tag=TAG_NORMAL,
        )
        reused = await self._submit_request(reused_request)
        reused_id = reused.summary.task_id
        if reused_id == a_id:
            raise AssertionError("expired request_id was still indexed")
        reused_terminal = await self._wait_terminal(reused_id)
        if _status(reused_terminal) != "SUCCEEDED":
            raise AssertionError(f"reused request_id failed: {reused_terminal}")
        await self._wait_resource_status(DEVICE_A, "FREE")
        return {
            "task_a_id": a_id,
            "task_b_id": b_id,
            "task_c_id": c_id,
            "busy_first": busy_first,
            "busy_retained": busy_retained,
            "expired_a": expired_a,
            "expired_b": expired_b,
            "clock_ack_1": clock_ack_1,
            "clock_ack_2": clock_ack_2,
            "reused_request_new_task_id": reused_id,
            "reused_status": _status(reused_terminal),
        }

    async def run(self, scenario: Scenario) -> dict[str, object]:
        await self.wait_ready()
        cases: dict[str, object] = {}
        if scenario == "main":
            cases["A5-01"] = await self._run_a5_01()
            cases["A5-02"] = await self._run_a5_02()
            cases["A5-03"] = await self._run_a5_03()
            cases["A5-04"] = await self._run_a5_04()
            cases["A5-05"] = await self._run_a5_05()
            cases["A5-12"] = await self._run_a5_12()
            cases["A5-11"] = await self._run_a5_11()
        elif scenario == "capacity":
            cases["A5-10"] = await self._run_capacity()
        else:
            cases["A5-06"] = await self._run_a5_06()
            a5_07, unknown_id = await self._run_a5_07()
            cases["A5-07"] = a5_07
            cases["A5-08"] = await self._run_a5_08()
            cases["A5-09"] = await self._run_a5_09()
            stop_unknown, stop_unknown_id = await self._run_stop_unknown()
            await self._advance_clock(1, 1100.0)
            expired_unknown = await self._expect_rejected(
                self._get.call(
                    task_control_pb2.GetTaskRequest(task_id=unknown_id),
                    timeout=5.0,
                ),
                "TASK_NOT_FOUND",
            )
            expired_stop_unknown = await self._expect_rejected(
                self._get.call(
                    task_control_pb2.GetTaskRequest(task_id=stop_unknown_id),
                    timeout=5.0,
                ),
                "TASK_NOT_FOUND",
            )
            occupancy_after_expiry = await self._resource_state(DEVICE_A)
            if (
                occupancy_after_expiry.get("status") != "OCCUPIED"
                or occupancy_after_expiry.get("owner_task_id") != stop_unknown_id
            ):
                raise AssertionError(
                    f"record expiry changed held claim: {occupancy_after_expiry!r}"
                )
            cases["A5-06"] = {
                **cases["A5-06"],
                "stop_unknown": stop_unknown,
                "unknown_expired_after_retention": expired_unknown,
                "stop_unknown_expired_after_retention": expired_stop_unknown,
                "occupancy_after_record_expiry": occupancy_after_expiry,
            }
        return {
            "pid": os.getpid(),
            "role": "probe",
            "scenario": scenario,
            "site_id": SITE_ID,
            "cases": cases,
            "steps": self._steps,
            "events": self._events,
            "versions": {
                "command-platform-builtin-task-contracts": version(
                    "command-platform-builtin-task-contracts"
                ),
                "command-platform-common-contracts": version("command-platform-common-contracts"),
                "command-platform-device-contracts": version("command-platform-device-contracts"),
                "command-platform-resource-contracts": version(
                    "command-platform-resource-contracts"
                ),
                "command-platform-sdk": version("command-platform-sdk"),
                "command-platform-task-contracts": version("command-platform-task-contracts"),
                "command-platform-task-control": version("command-platform-task-control"),
                "command-platform-device-manager": version("command-platform-device-manager"),
                "command-platform-resource-manager": version("command-platform-resource-manager"),
                "command-platform-mock-adapter": version("command-platform-mock-adapter"),
            },
        }


async def _run(endpoint: str, scenario: Scenario, control_dir: Path) -> dict[str, object]:
    session = await open_session(_client_config(endpoint))
    try:
        async with Node("p5-06-probe", session) as node:
            probe = _Probe(node, control_dir=control_dir)
            return await probe.run(scenario)
    finally:
        if not session.is_closed():  # pyright: ignore[reportUnknownMemberType]
            session.close()  # pyright: ignore[reportUnknownMemberType]


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument(
        "--scenario",
        choices=("main", "faults", "capacity"),
        required=True,
    )
    parser.add_argument("--control-dir", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    return parser.parse_args()


def main() -> None:
    """Run one isolated P5-06 probe process."""
    args = _parse_args()
    scenario = cast(Scenario, args.scenario)
    control_dir = cast(Path, args.control_dir)
    report_path = cast(Path, args.report)
    control_dir.mkdir(parents=True, exist_ok=True)
    report = asyncio.run(_run(str(args.endpoint), scenario, control_dir))
    _atomic_write_json(report_path, report)


if __name__ == "__main__":
    main()
