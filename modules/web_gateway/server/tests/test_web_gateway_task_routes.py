"""Task HTTP routes, strict input validation, OpenAPI, and shutdown tests."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from command_platform.tasks.v1 import task_control_pb2, task_pb2
from command_platform_sdk import ServiceRejectedError, ServiceTimeoutError
from command_platform_sdk.platform.contract.v1 import error_pb2
from tests.support.web_gateway_fakes import (
    FakeGatewayPlatform,
    make_task_info,
    make_task_summary,
)
from web_gateway.app import create_app
from web_gateway.config import GatewayConfig, parse_gateway_config

ROOT = Path(__file__).resolve().parents[4]
WEB_FIXTURES = ROOT / "tests" / "fixtures" / "web"
TASKS_FIXTURE = json.loads((WEB_FIXTURES / "tasks.json").read_text(encoding="utf-8"))
INVALID_FIXTURE = json.loads((WEB_FIXTURES / "invalid-inputs.json").read_text(encoding="utf-8"))
TASK_ID = "008e305f-858a-40ff-97ca-367535e997e0"

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


class _PlatformFactory:
    """Replace one runtime's real PlatformClient with a controllable fake."""

    def __init__(self, platform: FakeGatewayPlatform) -> None:
        self.platform = platform
        self.start_calls = 0

    async def start(
        self,
        config: GatewayConfig,
        *,
        session: object = None,
        codec: object = None,
        event_consumer: object = None,
    ) -> FakeGatewayPlatform:
        del config, session, codec, event_consumer
        self.start_calls += 1
        return self.platform


def _config() -> GatewayConfig:
    return parse_gateway_config(
        {
            "site_id": "site-a",
            "router": {"endpoint": "tcp/127.0.0.1:17447"},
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


@asynccontextmanager
async def _running_client(
    app: Any,
    *,
    raise_app_exceptions: bool = True,
) -> AsyncGenerator[httpx.AsyncClient]:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(
            app=app,
            raise_app_exceptions=raise_app_exceptions,
        )
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://gateway.test",
        ) as client:
            yield client


def _invalid_json_text(name: str) -> str:
    cases = INVALID_FIXTURE["json_document_cases"]
    for case in cases:
        if case["name"] == name:
            return str(case["text"])
    raise AssertionError(f"missing JSON case {name}")


async def test_task_routes_cover_all_operations_and_openapi_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P6-03: seven task operations work and OpenAPI exposes all ten operations."""
    platform = FakeGatewayPlatform(
        task_summaries=[
            make_task_summary(
                task_id="d4e8c7b9-2a6f-4e18-8c1a-6d9f0b2e3333",
                status=task_pb2.TASK_STATUS_UNKNOWN,
                revision=9007199254740993,
            )
        ]
    )
    factory = _PlatformFactory(platform)
    monkeypatch.setattr("web_gateway.runtime.PlatformClient", factory)
    app = create_app(_config())

    async with _running_client(app) as client:
        types_response = await client.get("/api/v1/task-types")
        assert types_response.status_code == 200
        assert types_response.json() == TASKS_FIXTURE["list_types_response"]

        submit_response = await client.post(
            "/api/v1/tasks",
            json=TASKS_FIXTURE["submit_request"],
        )
        assert submit_response.status_code == 202
        submitted = submit_response.json()
        assert submitted["summary"]["task_id"] == TASK_ID
        assert submitted["summary"]["status"] == "PENDING"
        assert submitted["params"] == TASKS_FIXTURE["submit_request"]["params"]
        assert len(platform.submit_requests) == 1

        list_response = await client.get("/api/v1/tasks")
        assert list_response.status_code == 200
        listed = list_response.json()["tasks"]
        assert [task["revision"] for task in listed] == ["9007199254740993"]
        assert listed[0]["status"] == "UNKNOWN"

        request_id = platform.submit_requests[0].request_id
        platform.get_task_infos[request_id] = make_task_info(task_id=TASK_ID)
        lookup = await client.get(f"/api/v1/tasks/by-request/{request_id}")
        assert lookup.status_code == 200
        assert lookup.json()["summary"]["task_id"] == TASK_ID
        assert platform.get_requests[-1] == task_control_pb2.GetTaskRequest(request_id=request_id)
        assert len(platform.submit_requests) == 1

        detail_response = await client.get(f"/api/v1/tasks/{TASK_ID}")
        assert detail_response.status_code == 200
        assert detail_response.json()["summary"]["status"] == "RUNNING"
        assert platform.get_requests[-1].task_id == TASK_ID
        assert platform.get_requests[-1].refresh_result is False

        refresh_response = await client.post(f"/api/v1/tasks/{TASK_ID}/refresh-result")
        assert refresh_response.status_code == 200
        assert platform.get_requests[-1].refresh_result is True

        cancel_response = await client.post(f"/api/v1/tasks/{TASK_ID}/cancel")
        assert cancel_response.status_code == 200
        assert cancel_response.json()["summary"]["status"] == "CANCELING"
        assert platform.cancel_requests == [task_control_pb2.CancelTaskRequest(task_id=TASK_ID)]

    assert factory.start_calls == 1
    assert platform.closed

    paths = app.openapi()["paths"]
    assert set(paths) == {
        "/api/v1/frames",
        "/api/v1/devices",
        "/api/v1/devices/{device_id}",
        "/api/v1/task-types",
        "/api/v1/tasks",
        "/api/v1/tasks/by-request/{request_id}",
        "/api/v1/tasks/{task_id}",
        "/api/v1/tasks/{task_id}/cancel",
        "/api/v1/tasks/{task_id}/refresh-result",
    }
    operations = {
        (path, method)
        for path, item in paths.items()
        for method in item
        if method in {"get", "post", "put", "patch", "delete"}
    }
    assert len(operations) == 10
    assert ("/api/v1/tasks", "post") in operations
    assert ("/api/v1/tasks/{task_id}/cancel", "post") in operations
    assert ("/api/v1/tasks/{task_id}/refresh-result", "post") in operations

    submit_openapi = paths["/api/v1/tasks"]["post"]
    body_schema = submit_openapi["requestBody"]["content"]["application/json"]["schema"]
    assert submit_openapi["requestBody"]["required"] is True
    assert body_schema["title"] == "SubmitTaskRequestJson"
    assert set(body_schema["properties"]) == {"request_id", "task_type", "params"}
    assert submit_openapi["responses"]["202"]["content"]["application/json"]["schema"][
        "$ref"
    ].endswith("/TaskInfoJson")


async def test_submit_route_rejects_strict_json_and_model_errors_without_submit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P6-03/W11: duplicate keys, NaN, forged fields, and invalid params are blocked."""
    platform = FakeGatewayPlatform()
    monkeypatch.setattr(
        "web_gateway.runtime.PlatformClient",
        _PlatformFactory(platform),
    )
    app = create_app(_config())

    async with _running_client(app) as client:
        for case_name in ("duplicate_key", "non_finite_number", "top_level_array"):
            response = await client.post(
                "/api/v1/tasks",
                content=_invalid_json_text(case_name),
                headers={"content-type": "application/json"},
            )
            assert response.status_code == 400
            assert response.json()["code"] == "INVALID_JSON"
        invalid_utf8 = await client.post(
            "/api/v1/tasks",
            content=b"\xff",
            headers={"content-type": "application/json"},
        )
        assert invalid_utf8.status_code == 400
        assert invalid_utf8.json()["code"] == "INVALID_JSON"

        missing_field = {
            "request_id": TASKS_FIXTURE["submit_request"]["request_id"],
            "task_type": "move_to",
        }
        missing_response = await client.post("/api/v1/tasks", json=missing_field)
        assert missing_response.status_code == 422
        assert missing_response.json()["code"] == "INVALID_REQUEST"
        assert missing_response.json()["field"] == "params"

        forged = {
            **TASKS_FIXTURE["submit_request"],
            "type_url": "type.googleapis.com/command_platform.builtin_tasks.v1.MoveToParams",
        }
        forged_response = await client.post("/api/v1/tasks", json=forged)
        assert forged_response.status_code == 422
        assert forged_response.json()["code"] == "INVALID_REQUEST"
        assert forged_response.json()["field"] == "type_url"

        invalid_params = {
            **TASKS_FIXTURE["submit_request"],
            "params": {
                **TASKS_FIXTURE["submit_request"]["params"],
                "unexpected": True,
            },
        }
        params_response = await client.post("/api/v1/tasks", json=invalid_params)
        assert params_response.status_code == 422
        assert params_response.json()["code"] == "INVALID_TASK_PARAMS"
        assert params_response.json()["field"] == "params"

    assert platform.submit_requests == []
    assert [entry[0] for entry in platform.task_timeouts] == ["list_types"]


async def test_list_tasks_query_validation_and_forwarding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P6-03: only status, task_type, limit are accepted and forwarded strictly."""
    platform = FakeGatewayPlatform(task_summaries=[make_task_summary(task_id=TASK_ID)])
    monkeypatch.setattr(
        "web_gateway.runtime.PlatformClient",
        _PlatformFactory(platform),
    )
    app = create_app(_config())

    async with _running_client(app) as client:
        response = await client.get(
            "/api/v1/tasks",
            params={"status": "RUNNING", "task_type": "move_to", "limit": 2},
        )
        assert response.status_code == 200
        request = platform.list_task_requests[0]
        assert request.status == task_pb2.TASK_STATUS_RUNNING
        assert request.HasField("status")
        assert request.task_type == "move_to"
        assert request.HasField("task_type")
        assert request.limit == 2

        for query, expected_status, expected_code, expected_field in [
            ({"status": "BAD"}, 422, "INVALID_REQUEST", "status"),
            ({"limit": -1}, 422, "INVALID_REQUEST", "limit"),
            ({"task_type": " move_to"}, 422, "INVALID_REQUEST", "task_type"),
            ({"foo": "bar"}, 400, "INVALID_REQUEST", "foo"),
        ]:
            invalid = await client.get("/api/v1/tasks", params=query)
            assert invalid.status_code == expected_status
            assert invalid.json()["code"] == expected_code
            assert invalid.json()["field"] == expected_field

        repeated = await client.get(
            "/api/v1/tasks",
            params=[("status", "RUNNING"), ("status", "FAILED")],
        )
        assert repeated.status_code == 400
        assert repeated.json()["code"] == "INVALID_REQUEST"
        assert repeated.json()["field"] == "status"

        malformed_key = await client.get("/api/v1/tasks", params={" bad": "value"})
        assert malformed_key.status_code == 400
        assert malformed_key.json()["code"] == "INVALID_REQUEST"
        assert "field" not in malformed_key.json()

    assert len(platform.list_task_requests) == 1


async def test_task_failures_and_unknown_remain_normal_202_and_200_responses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P6-03/W04/W10: execution failures and UNKNOWN are task state, not HTTP conflicts."""
    failed_info = make_task_info(
        task_id=TASK_ID,
        status=task_pb2.TASK_STATUS_FAILED,
        revision=2,
    )
    failed_info.summary.reason = "UNSUPPORTED_FRAME"
    unknown_info = make_task_info(
        task_id=TASK_ID,
        status=task_pb2.TASK_STATUS_UNKNOWN,
        revision=3,
    )
    unknown_info.summary.reason = "SUBMISSION_UNKNOWN"
    platform = FakeGatewayPlatform(
        submit_response=task_control_pb2.SubmitTaskResponse(task=failed_info),
        get_task_infos={TASK_ID: unknown_info},
    )
    monkeypatch.setattr(
        "web_gateway.runtime.PlatformClient",
        _PlatformFactory(platform),
    )
    app = create_app(_config())

    async with _running_client(app) as client:
        submitted = await client.post(
            "/api/v1/tasks",
            json=TASKS_FIXTURE["submit_request"],
        )
        assert submitted.status_code == 202
        assert submitted.json()["summary"]["status"] == "FAILED"
        assert submitted.json()["summary"]["reason"] == "UNSUPPORTED_FRAME"

        detail = await client.get(f"/api/v1/tasks/{TASK_ID}")
        assert detail.status_code == 200
        assert detail.json()["summary"]["status"] == "UNKNOWN"
        assert detail.json()["summary"]["reason"] == "SUBMISSION_UNKNOWN"
        assert platform.get_requests[-1].refresh_result is False


async def test_task_route_errors_return_structured_bodies_and_never_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P6-03/W07/W10: 409/404/503/504/500 use the common error model without retry."""
    platform = FakeGatewayPlatform()
    monkeypatch.setattr(
        "web_gateway.runtime.PlatformClient",
        _PlatformFactory(platform),
    )
    app = create_app(_config())

    async with _running_client(app, raise_app_exceptions=False) as client:
        platform.submit_error = ServiceRejectedError(
            error_pb2.Error(
                code=error_pb2.ERROR_CODE_REJECTED,
                reason="REQUEST_CONFLICT",
                message="request id already used",
            ),
            visible_replies=1,
        )
        conflict = await client.post(
            "/api/v1/tasks",
            json=TASKS_FIXTURE["submit_request"],
        )
        assert conflict.status_code == 409
        assert conflict.json() == {
            "code": "REQUEST_CONFLICT",
            "message": "request id already used",
        }
        assert len(platform.submit_requests) == 1

        platform.submit_error = ServiceRejectedError(
            error_pb2.Error(
                code=error_pb2.ERROR_CODE_BUSY,
                reason="BUSY",
                message="task capacity exhausted",
            ),
            visible_replies=1,
        )
        busy = await client.post(
            "/api/v1/tasks",
            json=TASKS_FIXTURE["submit_request"],
        )
        assert busy.status_code == 503
        assert busy.json() == {"code": "BUSY", "message": "task capacity exhausted"}
        assert len(platform.submit_requests) == 2

        platform.get_task_error = ServiceRejectedError(
            error_pb2.Error(
                code=error_pb2.ERROR_CODE_REJECTED,
                reason="TASK_NOT_FOUND",
                message="task not found",
            ),
            visible_replies=1,
        )
        missing = await client.get("/api/v1/tasks/missing")
        assert missing.status_code == 404
        assert missing.json() == {"code": "TASK_NOT_FOUND", "message": "task not found"}
        assert len(platform.get_requests) == 1
        lookup = await client.get(f"/api/v1/tasks/by-request/{TASK_ID}")
        assert lookup.status_code == 404
        assert lookup.json()["code"] == "TASK_NOT_FOUND"
        assert platform.get_requests[-1] == task_control_pb2.GetTaskRequest(request_id=TASK_ID)

        platform.cancel_task_error = ServiceTimeoutError(visible_replies=0)
        timed_out = await client.post(f"/api/v1/tasks/{TASK_ID}/cancel")
        assert timed_out.status_code == 504
        assert timed_out.json()["code"] == "TASK_CANCEL_TIMEOUT"
        assert "will not retry" in timed_out.json()["message"]
        assert len(platform.cancel_requests) == 1

        platform.list_types_error = RuntimeError("unexpected task failure")
        internal = await client.get("/api/v1/task-types")
        assert internal.status_code == 500
        assert internal.json() == {
            "code": "INTERNAL_ERROR",
            "message": "gateway internal error",
        }


async def test_shutdown_cancels_inflight_task_submit_before_platform_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P6-03: lifespan shutdown reclaims a local task write without downstream retry."""
    platform = FakeGatewayPlatform(block_task_operation="submit")
    monkeypatch.setattr(
        "web_gateway.runtime.PlatformClient",
        _PlatformFactory(platform),
    )
    app = create_app(_config())
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    transport = httpx.ASGITransport(app=app)
    client = httpx.AsyncClient(transport=transport, base_url="http://gateway.test")
    try:
        request_task = asyncio.create_task(
            client.post("/api/v1/tasks", json=TASKS_FIXTURE["submit_request"])
        )
        await asyncio.wait_for(platform.task_started.wait(), timeout=2.0)
        await lifespan.__aexit__(None, None, None)
        result = await asyncio.gather(request_task, return_exceptions=True)
    finally:
        await client.aclose()

    assert isinstance(result[0], asyncio.CancelledError) or request_task.cancelled()
    assert len(platform.submit_requests) == 1
    assert platform.active_task_calls == 0
    assert platform.cancelled_task_calls == 1
    assert platform.closed
    assert platform.events.index("task.cancelled:submit") < platform.events.index("platform.close")
