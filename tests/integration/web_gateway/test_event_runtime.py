"""Real SDK LIVE subscription and HTTP recovery integration for P6-04."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import zenoh
from google.protobuf import any_pb2

from command_platform.builtin_tasks.v1 import move_to_pb2
from command_platform.common.v1 import geometry_pb2
from command_platform.devices.v1 import device_pb2
from command_platform.devices.v1.bindings import DEVICE_CATALOG_SERVICE_BINDINGS
from command_platform.resources.v1 import resource_pb2
from command_platform.resources.v1.bindings import RESOURCE_SERVICE_BINDINGS
from command_platform.tasks.v1 import task_control_pb2, task_pb2
from command_platform.tasks.v1.bindings import TASK_CONTROL_SERVICE_BINDINGS
from command_platform_sdk import Node, open_session
from tests.support.router import RouterEndpoint
from tests.support.web_gateway_fakes import (
    FakeWebSocket,
    make_device_info,
    make_device_state,
    make_task_summary,
)
from web_gateway.app import create_app
from web_gateway.config import GatewayConfig, parse_gateway_config

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[3]
TASK_ID = "008e305f-858a-40ff-97ca-367535e997e0"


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


def _gateway_config(endpoint: str) -> GatewayConfig:
    return parse_gateway_config(
        {
            "site_id": "site-a",
            "router": {"endpoint": endpoint},
            "frames_file": "configs/frames.yaml",
            "device_queries": {
                "max_concurrency": 8,
                "single_timeout_ms": 500,
                "total_timeout_ms": 2000,
            },
            "websocket": {"queue_capacity": 8},
        },
        base_dir=ROOT,
    )


async def _wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met within timeout")
        await asyncio.sleep(0.01)


async def _wait_sent(websocket: FakeWebSocket, count: int) -> None:
    await _wait_until(lambda: len(websocket.sent) >= count)


async def _wait_services(endpoint: str) -> None:
    session = await open_session(_client_config(endpoint))
    try:
        async with Node("gateway-event-probe", session) as probe:
            device_get = DEVICE_CATALOG_SERVICE_BINDINGS.get
            resource_get = RESOURCE_SERVICE_BINDINGS.get
            task_get = TASK_CONTROL_SERVICE_BINDINGS.get
            clients = (
                probe.create_client(device_get.uid, device_get.spec),
                probe.create_client(resource_get.uid, resource_get.spec),
                probe.create_client(task_get.uid, task_get.spec),
            )
            await _wait_until(lambda: all(client.is_matching for client in clients))
    finally:
        session.close()  # pyright: ignore[reportUnknownMemberType]


def _publisher_matching(publisher: Any) -> bool:
    return bool(publisher.matching_status.matching)


def _params_any() -> any_pb2.Any:
    value = any_pb2.Any()
    value.Pack(
        move_to_pb2.MoveToParams(
            device_id="UAV-001",
            target=geometry_pb2.Position(
                local=geometry_pb2.LocalPosition(
                    frame_id="map2",
                    x=20.0,
                    y=35.0,
                    z=0.0,
                )
            ),
            speed_mps=1.0,
        )
    )
    return value


def _task_summary(
    status: task_pb2.TaskStatus,
    revision: int,
    *,
    reason: str = "",
) -> task_pb2.TaskSummary:
    summary = make_task_summary(
        task_id=TASK_ID,
        status=status,
        revision=revision,
    )
    summary.reason = reason
    return summary


@pytest.mark.asyncio
async def test_p604_dropped_live_event_recovers_by_http_without_ws_history(
    isolated_router: RouterEndpoint,
) -> None:
    """P6-04/W08: reconnect starts at ready only; lost LIVE state is recovered by GET."""
    info = make_device_info(
        "UAV-001",
        name="uav",
        actions=["navigation/navigate"],
    )
    state_a = make_device_state(
        "UAV-001",
        connected=True,
        x=10.0,
        y=5.0,
        observed_at="2026-12-26T10:00:00Z",
    )
    state_b = make_device_state(
        "UAV-001",
        connected=False,
        x=20.0,
        y=7.0,
        observed_at="2026-12-26T10:00:05Z",
    )
    current_device = state_a
    current_task = _task_summary(task_pb2.TASK_STATUS_RUNNING, 9)
    marker_task = _task_summary(
        task_pb2.TASK_STATUS_FAILED,
        9007199254740993,
        reason="RECOVERY_MARKER",
    )

    server_session = await open_session(_client_config(isolated_router.endpoint))
    try:
        raw_device: Any = server_session.declare_publisher(
            DEVICE_CATALOG_SERVICE_BINDINGS.state_uid
        )
        raw_task: Any = server_session.declare_publisher(TASK_CONTROL_SERVICE_BINDINGS.state_uid)
        async with Node("gateway-event-backend", server_session) as backend_node:

            async def get_device(
                _request: device_pb2.GetDeviceRequest,
            ) -> device_pb2.GetDeviceReply:
                record = device_pb2.DeviceRecord(info=info)
                record.state.CopyFrom(current_device)
                return device_pb2.GetDeviceReply(device=record)

            async def get_resource(
                _request: resource_pb2.GetRequest,
            ) -> resource_pb2.GetResponse:
                return resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_FREE)

            async def get_task(
                _request: task_control_pb2.GetTaskRequest,
            ) -> task_control_pb2.GetTaskResponse:
                task_info = task_pb2.TaskInfo(summary=current_task)
                task_info.params.CopyFrom(_params_any())
                return task_control_pb2.GetTaskResponse(task=task_info)

            device_bindings = DEVICE_CATALOG_SERVICE_BINDINGS
            resource_bindings = RESOURCE_SERVICE_BINDINGS
            task_bindings = TASK_CONTROL_SERVICE_BINDINGS
            backend_node.create_service(
                device_bindings.get.uid,
                device_bindings.get.spec,
                get_device,
            )
            backend_node.create_service(
                resource_bindings.get.uid,
                resource_bindings.get.spec,
                get_resource,
            )
            backend_node.create_service(
                task_bindings.get.uid,
                task_bindings.get.spec,
                get_task,
            )
            await _wait_services(isolated_router.endpoint)

            app = create_app(_gateway_config(isolated_router.endpoint))
            async with app.router.lifespan_context(app):
                await _wait_until(
                    lambda: _publisher_matching(raw_device) and _publisher_matching(raw_task)
                )
                runtime = app.state.runtime
                hub = runtime.event_hub
                platform = runtime.platform
                assert hub is not None
                assert platform is not None
                assert len(platform.client_uids) == 8
                assert platform.subscription_uids == (
                    DEVICE_CATALOG_SERVICE_BINDINGS.state_uid,
                    TASK_CONTROL_SERVICE_BINDINGS.state_uid,
                )

                first_socket = FakeWebSocket()
                first_serve = asyncio.create_task(hub.serve(first_socket))
                await _wait_sent(first_socket, 1)
                assert json.loads(first_socket.sent[0]) == {
                    "type": "ready",
                    "data": {},
                }

                raw_device.put(current_device.SerializeToString())
                raw_task.put(current_task.SerializeToString())
                await _wait_sent(first_socket, 3)
                first_messages = [json.loads(item) for item in first_socket.sent]
                assert first_messages[1]["type"] == "device.state"
                assert first_messages[1]["data"]["device_id"] == "UAV-001"
                assert first_messages[2]["type"] == "task.state"
                assert first_messages[2]["data"]["revision"] == "9"

                await first_socket.close(1000)
                await asyncio.wait_for(first_serve, timeout=2.0)
                assert hub.connection_count == 0

                second_socket = FakeWebSocket()
                second_serve = asyncio.create_task(hub.serve(second_socket))
                await _wait_sent(second_socket, 1)
                assert len(second_socket.sent) == 1
                assert json.loads(second_socket.sent[0])["type"] == "ready"

                raw_task.put(marker_task.SerializeToString())
                await _wait_sent(second_socket, 2)
                marker_payload = json.loads(second_socket.sent[1])
                assert marker_payload["type"] == "task.state"
                assert marker_payload["data"]["status"] == "FAILED"
                assert marker_payload["data"]["reason"] == "RECOVERY_MARKER"
                assert marker_payload["data"]["revision"] == "9007199254740993"

                await second_socket.close(1000)
                await asyncio.wait_for(second_serve, timeout=2.0)
                assert hub.connection_count == 0

                current_device = state_b
                current_task = _task_summary(
                    task_pb2.TASK_STATUS_FAILED,
                    10,
                    reason="DEVICE_BUSY",
                )
                raw_device.put(current_device.SerializeToString())
                raw_task.put(current_task.SerializeToString())

                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://gateway.test",
                ) as client:
                    device_response = await client.get("/api/v1/devices/UAV-001")
                    assert device_response.status_code == 200
                    device_body = device_response.json()
                    assert device_body["state"]["connected"] is False
                    assert device_body["state"]["observed_at"] == "2026-12-26T10:00:05Z"
                    assert device_body["state"]["pose"]["position"]["local"]["x"] == 20.0

                    task_response = await client.get(f"/api/v1/tasks/{TASK_ID}")
                    assert task_response.status_code == 200
                    task_body = task_response.json()
                    assert task_body["summary"]["status"] == "FAILED"
                    assert task_body["summary"]["reason"] == "DEVICE_BUSY"
                    assert task_body["summary"]["revision"] == "10"
    finally:
        server_session.close()  # pyright: ignore[reportUnknownMemberType]
