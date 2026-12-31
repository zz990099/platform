"""Real SDK Task Control service integration for P6-03 Gateway task routes."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
import zenoh
from google.protobuf import any_pb2

from command_platform.builtin_tasks.v1 import move_to_pb2
from command_platform.common.v1 import geometry_pb2
from command_platform.tasks.v1 import task_control_pb2, task_pb2
from command_platform.tasks.v1.bindings import TASK_CONTROL_SERVICE_BINDINGS
from command_platform_sdk import Node, ServiceHandlerError, open_session
from command_platform_sdk.platform.contract.v1 import error_pb2
from tests.support.router import RouterEndpoint
from web_gateway.app import create_app
from web_gateway.config import GatewayConfig, parse_gateway_config
from web_gateway.values import rfc3339_to_timestamp

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[3]
WEB_FIXTURES = ROOT / "tests" / "fixtures" / "web"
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
            "websocket": {"queue_capacity": 128},
        },
        base_dir=ROOT,
    )


async def _wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("Task Control services did not become matchable in time")
        await asyncio.sleep(0.01)


async def _wait_task_services(endpoint: str) -> None:
    session = await open_session(_client_config(endpoint))
    try:
        async with Node("gateway-task-service-probe", session) as probe:
            bindings = TASK_CONTROL_SERVICE_BINDINGS
            clients = (
                probe.create_client(bindings.list_types.uid, bindings.list_types.spec),
                probe.create_client(bindings.submit.uid, bindings.submit.spec),
                probe.create_client(bindings.get.uid, bindings.get.spec),
                probe.create_client(bindings.list.uid, bindings.list.spec),
                probe.create_client(bindings.cancel.uid, bindings.cancel.spec),
            )
            await _wait_until(lambda: all(client.is_matching for client in clients))
    finally:
        session.close()  # pyright: ignore[reportUnknownMemberType]


def _summary(
    status: task_pb2.TaskStatus,
    revision: int,
) -> task_pb2.TaskSummary:
    summary = task_pb2.TaskSummary(
        task_id=TASK_ID,
        task_type="move_to",
        status=status,
        revision=revision,
    )
    summary.created_at.CopyFrom(rfc3339_to_timestamp("2026-12-26T10:00:01Z"))
    return summary


def _params_any() -> any_pb2.Any:
    packed = any_pb2.Any()
    packed.Pack(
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
    return packed


def _task_info(
    status: task_pb2.TaskStatus,
    revision: int,
    *,
    params: any_pb2.Any | None = None,
) -> task_pb2.TaskInfo:
    info = task_pb2.TaskInfo(summary=_summary(status, revision))
    info.params.CopyFrom(_params_any() if params is None else params)
    return info


@pytest.mark.asyncio
async def test_p603_gateway_uses_real_task_control_services_without_retry(
    isolated_router: RouterEndpoint,
) -> None:
    """P6-03: all six routes cross real SDK clients and preserve exact request flags."""
    tasks_fixture = json.loads((WEB_FIXTURES / "tasks.json").read_text(encoding="utf-8"))
    server_session = await open_session(_client_config(isolated_router.endpoint))
    submit_requests: list[task_control_pb2.SubmitTaskRequest] = []
    get_requests: list[task_control_pb2.GetTaskRequest] = []
    list_requests: list[task_control_pb2.ListTasksRequest] = []
    cancel_requests: list[task_control_pb2.CancelTaskRequest] = []
    counts: dict[str, int] = {
        "list_types": 0,
        "submit": 0,
        "get": 0,
        "list": 0,
        "cancel": 0,
    }
    try:
        async with Node("fake-task-control", server_session) as server_node:
            bindings = TASK_CONTROL_SERVICE_BINDINGS

            async def list_types(
                _request: task_control_pb2.ListTaskTypesRequest,
            ) -> task_control_pb2.ListTaskTypesResponse:
                counts["list_types"] += 1
                raw_types = tasks_fixture["list_types_response"]["types"]
                return task_control_pb2.ListTaskTypesResponse(
                    types=[task_control_pb2.TaskTypeInfo(**raw) for raw in raw_types]
                )

            async def submit(
                request: task_control_pb2.SubmitTaskRequest,
            ) -> task_control_pb2.SubmitTaskResponse:
                counts["submit"] += 1
                submit_requests.append(request)
                return task_control_pb2.SubmitTaskResponse(
                    task=_task_info(
                        task_pb2.TASK_STATUS_PENDING,
                        1,
                        params=request.params,
                    )
                )

            async def get(
                request: task_control_pb2.GetTaskRequest,
            ) -> task_control_pb2.GetTaskResponse:
                counts["get"] += 1
                get_requests.append(request)
                if request.task_id == "missing":
                    raise ServiceHandlerError(
                        error_pb2.Error(
                            code=error_pb2.ERROR_CODE_REJECTED,
                            reason="TASK_NOT_FOUND",
                            message="task not found",
                        )
                    )
                if request.refresh_result:
                    return task_control_pb2.GetTaskResponse(
                        task=_task_info(task_pb2.TASK_STATUS_CANCELING, 7)
                    )
                return task_control_pb2.GetTaskResponse(
                    task=_task_info(task_pb2.TASK_STATUS_RUNNING, 5)
                )

            async def list_tasks(
                request: task_control_pb2.ListTasksRequest,
            ) -> task_control_pb2.ListTasksResponse:
                counts["list"] += 1
                list_requests.append(request)
                return task_control_pb2.ListTasksResponse(
                    tasks=[_summary(task_pb2.TASK_STATUS_UNKNOWN, 9007199254740993)]
                )

            async def cancel(
                request: task_control_pb2.CancelTaskRequest,
            ) -> task_control_pb2.CancelTaskResponse:
                counts["cancel"] += 1
                cancel_requests.append(request)
                return task_control_pb2.CancelTaskResponse(
                    task=_task_info(task_pb2.TASK_STATUS_CANCELING, 6)
                )

            server_node.create_service(
                bindings.list_types.uid, bindings.list_types.spec, list_types
            )
            server_node.create_service(bindings.submit.uid, bindings.submit.spec, submit)
            server_node.create_service(bindings.get.uid, bindings.get.spec, get)
            server_node.create_service(bindings.list.uid, bindings.list.spec, list_tasks)
            server_node.create_service(bindings.cancel.uid, bindings.cancel.spec, cancel)
            await _wait_task_services(isolated_router.endpoint)

            app = create_app(_gateway_config(isolated_router.endpoint))
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://gateway.test",
                ) as client:
                    types_response = await client.get("/api/v1/task-types")
                    assert types_response.status_code == 200
                    assert types_response.json() == tasks_fixture["list_types_response"]

                    submit_response = await client.post(
                        "/api/v1/tasks",
                        json=tasks_fixture["submit_request"],
                    )
                    assert submit_response.status_code == 202
                    assert submit_response.json()["summary"]["status"] == "PENDING"
                    assert (
                        submit_response.json()["params"]
                        == tasks_fixture["submit_request"]["params"]
                    )

                    list_response = await client.get(
                        "/api/v1/tasks",
                        params={"status": "UNKNOWN", "task_type": "move_to", "limit": 3},
                    )
                    assert list_response.status_code == 200
                    assert list_response.json()["tasks"][0]["revision"] == "9007199254740993"

                    detail_response = await client.get(f"/api/v1/tasks/{TASK_ID}")
                    assert detail_response.status_code == 200
                    assert detail_response.json()["summary"]["status"] == "RUNNING"

                    refresh_response = await client.post(f"/api/v1/tasks/{TASK_ID}/refresh-result")
                    assert refresh_response.status_code == 200
                    assert refresh_response.json()["summary"]["status"] == "CANCELING"

                    cancel_response = await client.post(f"/api/v1/tasks/{TASK_ID}/cancel")
                    assert cancel_response.status_code == 200
                    assert cancel_response.json()["summary"]["status"] == "CANCELING"

                    missing_response = await client.get("/api/v1/tasks/missing")
                    assert missing_response.status_code == 404
                    assert missing_response.json() == {
                        "code": "TASK_NOT_FOUND",
                        "message": "task not found",
                    }
    finally:
        server_session.close()  # pyright: ignore[reportUnknownMemberType]

    assert counts == {
        "list_types": 2,
        "submit": 1,
        "get": 3,
        "list": 1,
        "cancel": 1,
    }
    assert len(submit_requests) == 1
    assert submit_requests[0].request_id == "f4a82459-82ec-49ee-80ca-3ccf7fa98e2e"
    assert submit_requests[0].params == _params_any()
    assert [request.refresh_result for request in get_requests] == [False, True, False]
    assert list_requests[0].status == task_pb2.TASK_STATUS_UNKNOWN
    assert list_requests[0].HasField("status")
    assert list_requests[0].task_type == "move_to"
    assert list_requests[0].HasField("task_type")
    assert list_requests[0].limit == 3
    assert cancel_requests == [task_control_pb2.CancelTaskRequest(task_id=TASK_ID)]
