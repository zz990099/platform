"""FastAPI app assembly, read-only routes, request gate, and CLI tests."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
import uvicorn

import web_gateway.__main__ as gateway_main
import web_gateway.runtime as runtime_module
from command_platform.devices.v1 import device_pb2
from command_platform.resources.v1 import resource_pb2
from command_platform_sdk import ServiceTimeoutError, ServiceUnavailableError
from command_platform_sdk.platform.contract.v1 import error_pb2
from tests.support.web_gateway_fakes import (
    FakeDevicePlatform,
    make_device_info,
    make_device_state,
)
from web_gateway.app import create_app
from web_gateway.codec import MessageCodec
from web_gateway.config import GatewayConfig, parse_gateway_config
from web_gateway.errors import GatewayHttpError, stable_error_code, validation_http_error
from web_gateway.routes import get_device_service, get_runtime, get_task_service
from web_gateway.runtime import GatewayRuntime

ROOT = Path(__file__).resolve().parents[2]
WEB_FIXTURES = ROOT / "tests" / "fixtures" / "web"

pytestmark = pytest.mark.unit


class _PlatformFactory:
    """Class-like platform factory used in place of the real SDK Node during tests."""

    def __init__(self, platform: FakeDevicePlatform) -> None:
        self.platform = platform
        self.start_calls = 0
        self.configs: list[GatewayConfig] = []
        self.event_consumers: list[object] = []

    async def start(
        self,
        config: GatewayConfig,
        *,
        session: object = None,
        codec: object = None,
        event_consumer: object = None,
    ) -> FakeDevicePlatform:
        del session, codec
        self.start_calls += 1
        self.configs.append(config)
        self.event_consumers.append(event_consumer)
        return self.platform


def _config(
    *,
    max_concurrency: int = 8,
    single_timeout_ms: float = 500,
    total_timeout_ms: float = 2000,
) -> GatewayConfig:
    return parse_gateway_config(
        {
            "site_id": "site-a",
            "router": {"endpoint": "tcp/127.0.0.1:17447"},
            "frames_file": "configs/frames.yaml",
            "device_queries": {
                "max_concurrency": max_concurrency,
                "single_timeout_ms": single_timeout_ms,
                "total_timeout_ms": total_timeout_ms,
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


@pytest.mark.asyncio
async def test_frames_empty_devices_and_second_page_reuse_platform_entities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P6-02: frames and empty devices work; repeated pages reuse the one platform."""
    fake = FakeDevicePlatform()
    factory = _PlatformFactory(fake)
    monkeypatch.setattr(runtime_module, "PlatformClient", factory)
    app = create_app(_config())

    expected_frames: object = json.loads((WEB_FIXTURES / "frames.json").read_text(encoding="utf-8"))
    async with _running_client(app) as client:
        frames_response = await client.get("/api/v1/frames")
        assert frames_response.status_code == 200
        assert frames_response.json() == expected_frames

        first_page = await client.get("/api/v1/devices")
        second_page = await client.get("/api/v1/devices")
        assert first_page.status_code == 200
        assert first_page.json() == {"devices": []}
        assert second_page.status_code == 200
        assert second_page.json() == {"devices": []}
        assert factory.start_calls == 1
        assert fake.calls == [("list", ""), ("list", "")]
        assert not fake.closed

    assert factory.start_calls == 1
    assert fake.closed
    assert set(app.openapi()["paths"]) >= {
        "/api/v1/frames",
        "/api/v1/devices",
        "/api/v1/devices/{device_id}",
    }


@pytest.mark.asyncio
async def test_devices_route_preserves_partial_failures_and_omits_null_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """W06/W12: partial failures stay in a 200 array without null optional fields."""
    infos = [
        make_device_info("UAV-001", name="uav"),
        make_device_info("ROBOT-001", name="robot"),
    ]
    fake = FakeDevicePlatform(
        directory=infos,
        states={
            "UAV-001": make_device_state("UAV-001"),
            "ROBOT-001": ServiceTimeoutError(visible_replies=0),
        },
        resources={
            "UAV-001": resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_FREE),
            "ROBOT-001": ServiceUnavailableError(),
        },
    )
    factory = _PlatformFactory(fake)
    monkeypatch.setattr(runtime_module, "PlatformClient", factory)
    app = create_app(_config())

    async with _running_client(app) as client:
        response = await client.get("/api/v1/devices")

    assert response.status_code == 200
    devices = response.json()["devices"]
    assert [device["device_id"] for device in devices] == ["UAV-001", "ROBOT-001"]
    assert devices[1]["state_error"]["code"] == "DEVICE_LOOKUP_TIMEOUT"
    assert "state" not in devices[1]
    assert devices[1]["resource"] == {"status": "UNKNOWN"}
    assert devices[1]["resource_error"]["code"] == "NO_MATCHING_SERVICE"
    assert "owner_task_id" not in devices[1]["resource"]
    assert "ref_count" not in devices[1]["resource"]


@pytest.mark.asyncio
async def test_directory_failures_return_distinct_json_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """W12: empty success, unavailable, timeout, and busy errors are distinguishable."""
    info = make_device_info("UAV-001")
    fake = FakeDevicePlatform(directory=[info], states={"UAV-001": make_device_state("UAV-001")})
    factory = _PlatformFactory(fake)
    monkeypatch.setattr(runtime_module, "PlatformClient", factory)
    app = create_app(_config())

    async with _running_client(app) as client:
        fake.directory_error = ServiceUnavailableError()
        unavailable = await client.get("/api/v1/devices")
        assert unavailable.status_code == 503
        assert unavailable.json()["code"] == "NO_MATCHING_SERVICE"
        assert "field" not in unavailable.json()

        fake.directory_error = ServiceTimeoutError(visible_replies=0)
        timed_out = await client.get("/api/v1/devices")
        assert timed_out.status_code == 504
        assert timed_out.json()["code"] == "DEVICE_DIRECTORY_TIMEOUT"

        fake.directory_error = None
        fake.directory_reply_error = error_pb2.Error(
            code=error_pb2.ERROR_CODE_BUSY,
            reason="BUSY",
            message="directory busy",
        )
        busy = await client.get("/api/v1/devices")
        assert busy.status_code == 503
        assert busy.json() == {"code": "BUSY", "message": "directory busy"}


@pytest.mark.asyncio
async def test_device_detail_route_handles_offline_missing_unavailable_and_resource_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P6-02: offline snapshots work; only explicit not-found is 404."""
    info = make_device_info("UAV-001", name="uav")
    offline = make_device_state(
        "UAV-001",
        connected=False,
        with_orientation=False,
    )
    fake = FakeDevicePlatform(
        directory=[info],
        states={"UAV-001": offline},
        resources={
            "UAV-001": resource_pb2.GetResponse(status=resource_pb2.GetResponse.STATUS_FREE)
        },
        device_replies={
            "MISSING": device_pb2.GetDeviceReply(
                error=error_pb2.Error(
                    code=error_pb2.ERROR_CODE_UNSPECIFIED,
                    reason="DEVICE_NOT_FOUND",
                    message="not found",
                )
            ),
            "DOWN": ServiceUnavailableError(),
        },
    )
    factory = _PlatformFactory(fake)
    monkeypatch.setattr(runtime_module, "PlatformClient", factory)
    app = create_app(_config())

    async with _running_client(app) as client:
        offline_response = await client.get("/api/v1/devices/UAV-001")
        assert offline_response.status_code == 200
        body = offline_response.json()
        assert body["state"]["connected"] is False
        assert body["state"]["observed_at"] == "2026-12-26T10:00:00Z"
        assert "orientation" not in body["state"]["pose"]
        assert body["resource"] == {"status": "FREE"}
        assert "orientation_error" not in body["state"]["pose"]

        missing_response = await client.get("/api/v1/devices/MISSING")
        assert missing_response.status_code == 404
        assert missing_response.json()["code"] == "DEVICE_NOT_FOUND"

        unavailable_response = await client.get("/api/v1/devices/DOWN")
        assert unavailable_response.status_code == 503
        assert unavailable_response.json()["code"] == "NO_MATCHING_SERVICE"

        fake.resources["UAV-001"] = ServiceTimeoutError(visible_replies=0)
        resource_failure = await client.get("/api/v1/devices/UAV-001")
        assert resource_failure.status_code == 200
        failure_body = resource_failure.json()
        assert failure_body["state"]["device_id"] == "UAV-001"
        assert failure_body["resource"] == {"status": "UNKNOWN"}
        assert failure_body["resource_error"]["code"] == "TIMEOUT"


@pytest.mark.asyncio
async def test_request_gate_rejects_before_start_and_after_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P6-02: unready and closed Gateway return structured 503 responses."""
    fake = FakeDevicePlatform()
    factory = _PlatformFactory(fake)
    monkeypatch.setattr(runtime_module, "PlatformClient", factory)
    app = create_app(_config())
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://gateway.test") as client:
        before = await client.get("/api/v1/frames")
        assert before.status_code == 503
        assert before.json()["code"] == "SERVER_CLOSING"

        lifespan = app.router.lifespan_context(app)
        await lifespan.__aenter__()
        ready = await client.get("/api/v1/frames")
        assert ready.status_code == 200
        await lifespan.__aexit__(None, None, None)

        after = await client.get("/api/v1/frames")
        assert after.status_code == 503
        assert after.json()["code"] == "SERVER_CLOSING"


@pytest.mark.asyncio
async def test_shutdown_cancels_local_inflight_requests_before_closing_platform(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P6-02: shutdown reclaims HTTP work, then closes Gateway communication entities."""
    info = make_device_info("UAV-001")
    fake = FakeDevicePlatform(
        directory=[info],
        states={"UAV-001": make_device_state("UAV-001")},
        block_queries=True,
    )
    factory = _PlatformFactory(fake)
    monkeypatch.setattr(runtime_module, "PlatformClient", factory)
    app = create_app(_config())
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    transport = httpx.ASGITransport(app=app)
    client = httpx.AsyncClient(transport=transport, base_url="http://gateway.test")
    try:
        request_task = asyncio.create_task(client.get("/api/v1/devices"))
        await asyncio.wait_for(fake.query_started.wait(), timeout=2.0)
        await lifespan.__aexit__(None, None, None)
        results = await asyncio.gather(request_task, return_exceptions=True)
    finally:
        await client.aclose()

    assert isinstance(results[0], asyncio.CancelledError) or request_task.cancelled()
    runtime = app.state.runtime
    assert runtime.accepting is False
    assert runtime.in_flight_count == 0
    assert fake.active_children == 0
    assert fake.active_total == 0
    assert fake.closed
    assert fake.events.index("query.cancelled") < fake.events.index("platform.close")


@pytest.mark.asyncio
async def test_startup_failure_leaves_gateway_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P6-02: failed startup never admits requests."""

    class _FailingFactory:
        async def start(
            self,
            config: GatewayConfig,
            *,
            session: object = None,
            codec: object = None,
            event_consumer: object = None,
        ) -> object:
            del config, session, codec, event_consumer
            raise RuntimeError("startup failed")

    monkeypatch.setattr(runtime_module, "PlatformClient", _FailingFactory())
    app = create_app(_config())
    with pytest.raises(RuntimeError, match="startup failed"):
        async with app.router.lifespan_context(app):
            pass
    assert app.state.runtime.accepting is False


@pytest.mark.asyncio
async def test_unexpected_route_error_returns_structured_internal_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P6-02: unexpected failures use the common JSON 500 body."""
    fake = FakeDevicePlatform(directory_error=RuntimeError("directory exploded"))
    factory = _PlatformFactory(fake)
    monkeypatch.setattr(runtime_module, "PlatformClient", factory)
    app = create_app(_config())
    async with _running_client(app, raise_app_exceptions=False) as client:
        response = await client.get("/api/v1/devices")
    assert response.status_code == 500
    assert response.json() == {
        "code": "INTERNAL_ERROR",
        "message": "gateway internal error",
    }


def test_error_helpers_and_route_dependencies_cover_invalid_state() -> None:
    """P6-02: blank error inputs normalize and unready dependencies fail closed."""
    assert stable_error_code(" BAD ", "FALLBACK") == "FALLBACK"
    normalized = GatewayHttpError(500, " ", " ")
    assert normalized.code == "GATEWAY_ERROR"
    assert normalized.message == "GATEWAY_ERROR"
    assert normalized.as_response().model_dump() == {
        "code": "GATEWAY_ERROR",
        "message": "GATEWAY_ERROR",
        "field": None,
    }
    empty_validation = validation_http_error([])
    assert empty_validation.status_code == 422
    assert empty_validation.message == "request validation failed"
    validation_cases: list[tuple[list[dict[str, object]], str]] = [
        ([{"loc": None, "msg": ""}], "request validation failed"),
        ([{"loc": [], "msg": "missing field"}], "missing field"),
        ([{"loc": ["query", " bad"], "msg": "bad field"}], "bad field"),
    ]
    for validation_errors, expected_message in validation_cases:
        converted = validation_http_error(validation_errors)
        assert converted.status_code == 422
        assert converted.field is None
        assert converted.message == expected_message

    invalid_request = cast(
        Any,
        SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(runtime=object()))),
    )
    with pytest.raises(RuntimeError, match="not initialized"):
        get_runtime(invalid_request)

    config = _config()
    codec = MessageCodec()
    runtime = GatewayRuntime(config, codec)
    assert runtime.config is config
    assert runtime.codec is codec
    assert runtime.platform is None
    assert runtime.device_service is None
    assert runtime.task_service is None
    assert runtime.event_hub is None
    assert runtime.accepting is False
    assert runtime.in_flight_count == 0
    with pytest.raises(GatewayHttpError) as unready:
        get_device_service(runtime)
    assert unready.value.status_code == 503
    assert unready.value.code == "SERVER_NOT_READY"
    with pytest.raises(GatewayHttpError) as task_unready:
        get_task_service(runtime)
    assert task_unready.value.status_code == 503
    assert task_unready.value.code == "SERVER_NOT_READY"


@pytest.mark.asyncio
async def test_runtime_start_is_single_use_and_close_is_idempotent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P6-02: the runtime starts once and closes the platform once."""
    fake = FakeDevicePlatform()
    factory = _PlatformFactory(fake)
    monkeypatch.setattr(runtime_module, "PlatformClient", factory)
    runtime = GatewayRuntime(_config(), MessageCodec())
    assert runtime.platform is None
    await runtime.start()
    assert runtime.accepting
    assert runtime.platform is fake
    assert runtime.device_service is not None
    assert runtime.task_service is not None
    assert runtime.event_hub is not None
    assert len(factory.event_consumers) == 1
    assert callable(factory.event_consumers[0])
    with pytest.raises(RuntimeError, match="only start once"):
        await runtime.start()
    await runtime.close()
    await runtime.close()
    assert runtime.accepting is False
    assert runtime.platform is None
    assert runtime.device_service is None
    assert runtime.task_service is None
    assert runtime.event_hub is None
    assert fake.closed

    unstarted = GatewayRuntime(_config(), MessageCodec())
    await unstarted.close()
    with pytest.raises(RuntimeError, match="only start once"):
        await unstarted.start()


@pytest.mark.asyncio
async def test_runtime_start_closes_platform_if_device_service_creation_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P6-02: downstream service construction failure releases the created platform."""
    fake = FakeDevicePlatform()
    factory = _PlatformFactory(fake)
    monkeypatch.setattr(runtime_module, "PlatformClient", factory)

    def fail_service(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("device service setup failed")

    monkeypatch.setattr(runtime_module, "DeviceSnapshotService", fail_service)
    runtime = GatewayRuntime(_config(), MessageCodec())
    with pytest.raises(RuntimeError, match="device service setup failed"):
        await runtime.start()
    assert fake.closed
    assert runtime.accepting is False
    assert runtime.platform is None
    assert runtime.device_service is None


@pytest.mark.asyncio
async def test_runtime_start_closes_platform_if_task_service_creation_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P6-03: task service setup failure releases the already-created platform."""
    fake = FakeDevicePlatform()
    factory = _PlatformFactory(fake)
    monkeypatch.setattr(runtime_module, "PlatformClient", factory)

    def fail_service(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("task service setup failed")

    monkeypatch.setattr(runtime_module, "TaskService", fail_service)
    runtime = GatewayRuntime(_config(), MessageCodec())
    with pytest.raises(RuntimeError, match="task service setup failed"):
        await runtime.start()
    assert fake.closed
    assert runtime.accepting is False
    assert runtime.platform is None
    assert runtime.device_service is None
    assert runtime.task_service is None
    assert runtime.event_hub is None


def test_cli_loads_config_and_runs_single_uvicorn_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P6-02: bad config fails before serving; valid config uses one worker."""
    frames_path = tmp_path / "frames.yaml"
    frames_path.write_text("default_frame: map1\ntransforms: []\n", encoding="utf-8")
    config_path = tmp_path / "gateway.yaml"
    config_path.write_text(
        "site_id: site-a\n"
        "router: {endpoint: tcp/127.0.0.1:17447}\n"
        "frames_file: frames.yaml\n"
        "device_queries: {max_concurrency: 2, single_timeout_ms: 50, total_timeout_ms: 100}\n"
        "websocket: {queue_capacity: 4}\n",
        encoding="utf-8",
    )
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def fake_run(*args: object, **kwargs: object) -> None:
        calls.append((args, kwargs))

    monkeypatch.setattr(uvicorn, "run", fake_run)
    assert (
        gateway_main.main(["--config", str(config_path), "--host", "0.0.0.0", "--port", "9090"])
        == 0
    )
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert len(args) == 1
    assert kwargs == {"host": "0.0.0.0", "port": 9090, "log_level": "info"}

    bad_config = tmp_path / "bad.yaml"
    bad_config.write_text("frames_file: missing.yaml\n", encoding="utf-8")
    calls.clear()
    assert gateway_main.main(["--config", str(bad_config)]) == 2
    assert calls == []
    assert gateway_main.main(["--config", str(config_path), "--port", "0"]) == 2
    assert calls == []

    parsed = gateway_main.parse_args(["--config", "gateway.yaml"])
    assert parsed.host == "127.0.0.1"
    assert parsed.port == 8080
