"""P6-08 real three-device Router, service, Gateway, and browser integration."""

from __future__ import annotations

import asyncio
import json
import math
from pathlib import Path
from typing import cast

import pytest
import zenoh

from command_platform.devices.v1 import device_pb2
from command_platform.resources.v1 import resource_pb2
from command_platform.tasks.v1 import task_control_pb2
from command_platform_contracts.devices.v1.bindings import DEVICE_CATALOG_SERVICE_BINDINGS
from command_platform_contracts.resources.v1.bindings import RESOURCE_SERVICE_BINDINGS
from command_platform_contracts.tasks.v1.bindings import TASK_CONTROL_SERVICE_BINDINGS
from command_platform_sdk import Node, ServiceClient, open_session
from tests.support.phase6_site import (
    EXPECTED_DEVICE_IDS,
    SITE_ID,
    start_phase6_site,
)
from tests.support.router import RouterEndpoint

pytestmark = pytest.mark.integration


def _client_config(endpoint: str) -> zenoh.Config:
    return zenoh.Config.from_json5(
        json.dumps(
            {
                "mode": "client",
                "connect": {"endpoints": [endpoint]},
                "scouting": {
                    "multicast": {"enabled": False},
                    "gossip": {"enabled": False},
                },
            }
        )
    )


async def _wait_matching(
    *,
    devices: ServiceClient[device_pb2.ListDevicesRequest, device_pb2.ListDevicesReply],
    device_get: ServiceClient[device_pb2.GetDeviceRequest, device_pb2.GetDeviceReply],
    resource_get: ServiceClient[resource_pb2.GetRequest, resource_pb2.GetResponse],
    list_types: ServiceClient[
        task_control_pb2.ListTaskTypesRequest,
        task_control_pb2.ListTaskTypesResponse,
    ],
    timeout_s: float = 8.0,
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while not (
        devices.is_matching
        and device_get.is_matching
        and resource_get.is_matching
        and list_types.is_matching
    ):
        if loop.time() >= deadline:
            raise TimeoutError("P6-08 SDK probe services did not become matchable")
        await asyncio.sleep(0.01)


async def _probe_real_services(endpoint: str) -> None:
    session = await open_session(_client_config(endpoint))
    try:
        async with Node("phase6-sdk-probe", session) as probe:
            device_bindings = DEVICE_CATALOG_SERVICE_BINDINGS
            resource_bindings = RESOURCE_SERVICE_BINDINGS
            task_bindings = TASK_CONTROL_SERVICE_BINDINGS
            devices: ServiceClient[
                device_pb2.ListDevicesRequest,
                device_pb2.ListDevicesReply,
            ] = probe.create_client(device_bindings.list.uid, device_bindings.list.spec)
            device_get: ServiceClient[
                device_pb2.GetDeviceRequest,
                device_pb2.GetDeviceReply,
            ] = probe.create_client(device_bindings.get.uid, device_bindings.get.spec)
            resource_get: ServiceClient[
                resource_pb2.GetRequest,
                resource_pb2.GetResponse,
            ] = probe.create_client(resource_bindings.get.uid, resource_bindings.get.spec)
            list_types: ServiceClient[
                task_control_pb2.ListTaskTypesRequest,
                task_control_pb2.ListTaskTypesResponse,
            ] = probe.create_client(
                task_bindings.list_types.uid,
                task_bindings.list_types.spec,
            )
            await _wait_matching(
                devices=devices,
                device_get=device_get,
                resource_get=resource_get,
                list_types=list_types,
            )

            listed = await devices.call(device_pb2.ListDevicesRequest(), timeout=2.0)
            assert tuple(info.device_id for info in listed.devices) == EXPECTED_DEVICE_IDS
            by_id = {info.device_id: info for info in listed.devices}
            assert list(by_id["ROBOT-001"].supported_actions) == ["navigation/navigate"]
            assert list(by_id["UAV-001"].supported_actions) == ["navigation/navigate"]
            assert list(by_id["DOG-001"].supported_actions) == []

            expected_pose = {
                "ROBOT-001": ("map1", 10.0, 10.0, 0.0, 0.0),
                "UAV-001": ("map2", 10.0, 5.0, 0.0, 0.0),
                "DOG-001": ("map3", 20.0, 30.0, 0.0, 45.0),
            }
            for device_id in EXPECTED_DEVICE_IDS:
                reply = await device_get.call(
                    device_pb2.GetDeviceRequest(device_id=device_id),
                    timeout=2.0,
                )
                assert reply.WhichOneof("outcome") == "device"
                record = reply.device
                assert record.state.device_id == device_id
                assert record.state.connected is True
                local = record.state.pose.position.local
                frame, x, y, z, yaw_deg = expected_pose[device_id]
                assert local.frame_id == frame
                assert math.isclose(local.x, x, rel_tol=0.0, abs_tol=1e-6)
                assert math.isclose(local.y, y, rel_tol=0.0, abs_tol=1e-6)
                assert math.isclose(local.z, z, rel_tol=0.0, abs_tol=1e-6)
                yaw = math.radians(yaw_deg) / 2.0
                assert math.isclose(
                    record.state.pose.orientation.z,
                    math.sin(yaw),
                    rel_tol=0.0,
                    abs_tol=1e-6,
                )
                assert math.isclose(
                    record.state.pose.orientation.w,
                    math.cos(yaw),
                    rel_tol=0.0,
                    abs_tol=1e-6,
                )

                resource = await resource_get.call(
                    resource_pb2.GetRequest(
                        resource=resource_pb2.ResourceKey(
                            site_id=SITE_ID,
                            resource_id=device_id,
                        )
                    ),
                    timeout=2.0,
                )
                assert resource.status == resource_pb2.GetResponse.STATUS_FREE

            types = await list_types.call(
                task_control_pb2.ListTaskTypesRequest(),
                timeout=2.0,
            )
            move_to = next(entry for entry in types.types if entry.task_type == "move_to")
            assert move_to.params_type == "command_platform.tasks.v1.MoveToParams"
            assert move_to.feedback_type == "command_platform.devices.v1.NavigateFeedback"
            assert move_to.result_type == "command_platform.devices.v1.NavigateResult"
    finally:
        session.close()  # pyright: ignore[reportUnknownMemberType]


def _read_json(path: Path) -> dict[str, object]:
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return cast(dict[str, object], raw)


def _dict_items(report: dict[str, object], key: str) -> list[dict[str, object]]:
    raw = report.get(key)
    assert isinstance(raw, list)
    items = cast(list[object], raw)
    assert all(isinstance(item, dict) for item in items)
    return [cast(dict[str, object], item) for item in items]


def _require_report(value: dict[str, object] | None, label: str) -> dict[str, object]:
    assert value is not None, f"{label} report was not written"
    return value


def _events_for_task(
    resource_report: dict[str, object],
    *,
    task_id: str,
    operation: str,
) -> list[dict[str, object]]:
    return [
        event
        for event in _dict_items(resource_report, "events")
        if event.get("task_id") == task_id and event.get("operation") == operation
    ]


def _claim_for_device(
    resource_report: dict[str, object],
    *,
    device_id: str,
    status: str,
    owner_task_id: str | None = None,
) -> dict[str, object]:
    for event in _dict_items(resource_report, "events"):
        if (
            event.get("operation") == "get"
            and event.get("resource_id") == device_id
            and event.get("status") == status
            and (owner_task_id is None or event.get("owner_task_id") == owner_task_id)
        ):
            return event
    raise AssertionError(
        f"resource event not found: device={device_id} status={status} owner={owner_task_id}"
    )


@pytest.mark.asyncio
async def test_p608_real_three_device_browser_flow(
    isolated_router: RouterEndpoint,
    tmp_path: Path,
    built_web: Path,
) -> None:
    """P6-08 W01-W04/G02/G07: real services, Gateway, static UI, and exact task flow."""
    assert built_web.is_file()
    e2e_report_path = tmp_path / "full-flow-e2e.json"
    with start_phase6_site(endpoint=isolated_router.endpoint, tmp_path=tmp_path) as site:
        await _probe_real_services(site.endpoint)
        site.run_browser_spec("e2e-real/full-flow.spec.ts", e2e_report_path)
        proxied = site.get_json("/api/v1/devices/UAV-001", via_web=True)
        assert proxied["resource"] == {"status": "FREE"}

    resource_report = _require_report(site.resource_report, "resource manager")
    device_report = _require_report(site.device_report, "device manager")
    e2e = _read_json(e2e_report_path)
    assert e2e["scenario"] == "full_flow"
    task_id = cast(str, e2e["task_id"])
    wrong_task_id = cast(str, e2e["wrong_frame_task_id"])
    assert e2e["final_status"] == "SUCCEEDED"
    assert e2e["resource_status"] == "FREE"
    pointer = cast(dict[str, object], e2e["pointer"])
    assert cast(float, pointer["pixel_error_x"]) <= 0.51
    assert cast(float, pointer["pixel_error_y"]) <= 0.51

    commands = _dict_items(device_report, "commands")
    assert len(commands) == 1
    command = commands[0]
    assert command["task_id"] == task_id
    assert command["device_id"] == "UAV-001"
    assert command["frame_id"] == "map2"
    assert command["x"] == 20.0
    assert command["y"] == 35.0
    assert command["z"] == 0.0
    assert command["speed_mps"] == 1.0
    assert command["status"] == "SUCCEEDED"
    assert command["stop_confirmed"] is True
    assert command["goal_id"] == command["claim_id"]
    assert all(item["task_id"] != wrong_task_id for item in commands)

    acquires = _events_for_task(resource_report, task_id=task_id, operation="acquire")
    releases = _events_for_task(resource_report, task_id=task_id, operation="release")
    assert len(acquires) == 1
    assert acquires[0]["status"] == "GRANTED"
    assert acquires[0]["claim_id"] == command["goal_id"]
    assert len(releases) == 1
    assert releases[0]["status"] == "RELEASED"
    occupied = _claim_for_device(
        resource_report,
        device_id="UAV-001",
        status="OCCUPIED",
        owner_task_id=task_id,
    )
    assert occupied["ref_count"] == 1
    assert not any(
        event.get("task_id") == wrong_task_id for event in _dict_items(resource_report, "events")
    )
    assert resource_report["active"] == []

    assert device_report["runtime_closed"] is True
    assert device_report["active_sessions_after_close"] == 0
    assert device_report["session_open_after_runtime_close"] is True
    assert resource_report["runtime_closed"] is True
    assert resource_report["session_open_after_runtime_close"] is True


@pytest.mark.asyncio
async def test_p608_cancel_conflict_and_natural_completion(
    isolated_router: RouterEndpoint,
    tmp_path: Path,
    built_web: Path,
) -> None:
    """P6-08 W02/W10: delayed stop holds occupancy; BUSY never enqueues; success wins."""
    assert built_web.is_file()
    e2e_report_path = tmp_path / "cancel-conflict-e2e.json"
    with start_phase6_site(endpoint=isolated_router.endpoint, tmp_path=tmp_path) as site:
        await _probe_real_services(site.endpoint)
        site.run_browser_spec("e2e-real/cancel-conflict.spec.ts", e2e_report_path)

    resource_report = _require_report(site.resource_report, "resource manager")
    device_report = _require_report(site.device_report, "device manager")
    e2e = _read_json(e2e_report_path)
    tasks = cast(dict[str, object], e2e["tasks"])
    task_a = cast(str, tasks["a"])
    task_b = cast(str, tasks["b"])
    task_c = cast(str, tasks["c"])
    task_d = cast(str, tasks["d"])
    assert e2e["enqueue_count"] == 3
    assert e2e["natural_completion_without_stop_release"] is True
    assert e2e["final_resource_status"] == "FREE"

    commands = _dict_items(device_report, "commands")
    by_task = {cast(str, command["task_id"]): command for command in commands}
    assert set(by_task) == {task_a, task_c, task_d}
    assert task_b not in by_task
    assert by_task[task_a]["status"] == "CANCELED"
    assert by_task[task_a]["stop_confirmed"] is True
    assert by_task[task_c]["status"] == "SUCCEEDED"
    assert by_task[task_d]["status"] == "SUCCEEDED"
    assert by_task[task_d]["stop_confirmed"] is True
    stop_requests = _dict_items(device_report, "stop_requests")
    assert {item["task_id"] for item in stop_requests} == {task_a, task_d}

    events = _dict_items(resource_report, "events")
    acquire_a = _events_for_task(resource_report, task_id=task_a, operation="acquire")
    acquire_b = _events_for_task(resource_report, task_id=task_b, operation="acquire")
    release_a = _events_for_task(resource_report, task_id=task_a, operation="release")
    assert len(acquire_a) == 1 and acquire_a[0]["status"] == "GRANTED"
    assert len(acquire_b) == 1 and acquire_b[0]["status"] == "BUSY"
    assert len(release_a) == 1 and release_a[0]["status"] == "RELEASED"
    assert acquire_a[0]["claim_id"] == by_task[task_a]["goal_id"]
    assert cast(int, acquire_b[0]["sequence"]) < cast(int, release_a[0]["sequence"])
    assert not _events_for_task(resource_report, task_id=task_b, operation="release")

    for task_id, device_command in ((task_c, by_task[task_c]), (task_d, by_task[task_d])):
        acquired = _events_for_task(resource_report, task_id=task_id, operation="acquire")
        released = _events_for_task(resource_report, task_id=task_id, operation="release")
        assert len(acquired) == 1 and acquired[0]["status"] == "GRANTED"
        assert acquired[0]["claim_id"] == device_command["goal_id"]
        assert len(released) == 1 and released[0]["status"] == "RELEASED"
    assert resource_report["active"] == []
    assert any(
        event.get("operation") == "acquire"
        and event.get("status") == "BUSY"
        and event.get("task_id") == task_b
        for event in events
    )


@pytest.mark.asyncio
async def test_p608_browser_disconnect_and_running_reload(
    isolated_router: RouterEndpoint,
    tmp_path: Path,
    built_web: Path,
) -> None:
    """P6-08 W08: service completion survives page WS loss and running reload."""
    assert built_web.is_file()
    e2e_report_path = tmp_path / "reconnect-e2e.json"
    with start_phase6_site(endpoint=isolated_router.endpoint, tmp_path=tmp_path) as site:
        await _probe_real_services(site.endpoint)
        site.run_browser_spec("e2e-real/reconnect.spec.ts", e2e_report_path)

    resource_report = _require_report(site.resource_report, "resource manager")
    device_report = _require_report(site.device_report, "device manager")
    e2e = _read_json(e2e_report_path)
    tasks = cast(dict[str, object], e2e["tasks"])
    disconnected_task = cast(str, tasks["complete_while_disconnected"])
    reloaded_task = cast(str, tasks["reload_while_running"])
    assert e2e["enqueue_count"] == 2
    assert e2e["final_status"] == "SUCCEEDED"
    assert e2e["final_resource_status"] == "FREE"

    commands = _dict_items(device_report, "commands")
    assert len(commands) == 2
    by_task = {cast(str, command["task_id"]): command for command in commands}
    assert set(by_task) == {disconnected_task, reloaded_task}
    assert by_task[disconnected_task]["status"] == "SUCCEEDED"
    assert by_task[reloaded_task]["status"] == "SUCCEEDED"
    assert all(command["stop_confirmed"] is True for command in commands)

    for task_id, command in by_task.items():
        acquired = _events_for_task(resource_report, task_id=task_id, operation="acquire")
        released = _events_for_task(resource_report, task_id=task_id, operation="release")
        assert len(acquired) == 1 and acquired[0]["status"] == "GRANTED"
        assert acquired[0]["claim_id"] == command["goal_id"]
        assert len(released) == 1 and released[0]["status"] == "RELEASED"
    assert resource_report["active"] == []
