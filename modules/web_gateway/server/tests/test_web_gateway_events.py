"""WebSocket hub, route, thread handoff, and slow-connection isolation tests."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi import FastAPI
from starlette.types import Message, Scope

import web_gateway.platform_client as platform_client_module
from command_platform_runtime import MetricsRegistry
from tests.support.web_gateway_fakes import (
    FakeNode,
    FakeSession,
    FakeWebSocket,
    make_device_state,
)
from web_gateway.app import create_app
from web_gateway.config import GatewayConfig, parse_gateway_config
from web_gateway.events import WebSocketHub
from web_gateway.models import DeviceStateEvent, TaskStateEvent
from web_gateway.platform_client import EventConsumer, PlatformClient

ROOT = Path(__file__).resolve().parents[4]
WEB_FIXTURES = ROOT / "tests" / "fixtures" / "web"
RAW_EVENTS = cast(
    list[dict[str, Any]],
    json.loads((WEB_FIXTURES / "events.json").read_text(encoding="utf-8")),
)
DEVICE_EVENT = DeviceStateEvent.model_validate(RAW_EVENTS[1])
TASK_EVENT = TaskStateEvent.model_validate(RAW_EVENTS[2])
TASK_TERMINAL_EVENT = TaskStateEvent.model_validate(RAW_EVENTS[3])

pytestmark = pytest.mark.unit


class _EventPlatform:
    """Minimal platform double for runtime and WebSocket lifecycle tests."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.closed = False

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.events.append("platform.close")


class _EventPlatformFactory:
    """Capture the event consumer passed into the runtime-owned PlatformClient."""

    def __init__(self, platform: _EventPlatform) -> None:
        self.platform = platform
        self.event_consumers: list[EventConsumer | None] = []

    async def start(
        self,
        config: GatewayConfig,
        *,
        session: object = None,
        codec: object = None,
        event_consumer: EventConsumer | None = None,
    ) -> _EventPlatform:
        del config, session, codec
        self.event_consumers.append(event_consumer)
        return self.platform


def _config(*, queue_capacity: int = 4) -> GatewayConfig:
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
            "websocket": {"queue_capacity": queue_capacity},
        },
        base_dir=ROOT,
    )


async def _wait_until(predicate: Callable[[], bool], timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met within timeout")
        await asyncio.sleep(0.001)


async def _wait_sent(websocket: FakeWebSocket, count: int) -> None:
    await _wait_until(lambda: len(websocket.sent) >= count)


@dataclass(slots=True)
class _ASGIWebSocket:
    incoming: asyncio.Queue[Message]
    outgoing: asyncio.Queue[Message]
    task: asyncio.Task[None]

    async def receive(self) -> Message:
        return await asyncio.wait_for(self.outgoing.get(), timeout=2.0)

    async def receive_json(self) -> dict[str, Any]:
        message = await self.receive()
        assert message["type"] == "websocket.send"
        text = message.get("text")
        assert isinstance(text, str)
        parsed = json.loads(text)
        assert isinstance(parsed, dict)
        return cast(dict[str, Any], parsed)

    async def close(self) -> None:
        await self.incoming.put({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(self.task, timeout=2.0)


async def _open_websocket(app: FastAPI, path: str) -> _ASGIWebSocket:
    incoming: asyncio.Queue[Message] = asyncio.Queue()
    outgoing: asyncio.Queue[Message] = asyncio.Queue()
    scope: Scope = {
        "type": "websocket",
        "path": path,
        "raw_path": path.encode("ascii"),
        "root_path": "",
        "scheme": "ws",
        "query_string": b"",
        "headers": [],
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
        "subprotocols": [],
        "state": {},
        "extensions": {"websocket.http.response": {}},
    }

    async def receive() -> Message:
        return await incoming.get()

    async def send(message: Message) -> None:
        await outgoing.put(message)

    task = asyncio.create_task(app(scope, receive, send))
    await incoming.put({"type": "websocket.connect"})
    return _ASGIWebSocket(incoming=incoming, outgoing=outgoing, task=task)


def test_websocket_hub_requires_positive_queue_capacity() -> None:
    """P6-04: queue capacity is a positive non-bool integer."""
    for value in (0, -1, True, "4"):
        with pytest.raises(ValueError, match="queue_capacity"):
            WebSocketHub(queue_capacity=cast(Any, value))


@pytest.mark.asyncio
async def test_websocket_hub_tracks_connection_gauge() -> None:
    """The internal metrics follow accepted, active, and closed connections."""
    metrics = MetricsRegistry()
    hub = WebSocketHub(queue_capacity=4, metrics=metrics)
    assert metrics.get("command_platform_gateway_websocket_connections") is None
    assert metrics.get("command_platform_gateway_websocket_queued_frames") is None
    assert metrics.get("command_platform_gateway_websocket_sender_tasks") is None
    assert metrics.get("command_platform_gateway_websocket_max_queue_depth") is None
    websocket = FakeWebSocket()
    task = asyncio.create_task(hub.serve(websocket))
    await _wait_sent(websocket, 1)
    assert metrics.get("command_platform_gateway_websocket_connections") == 1.0
    assert metrics.get("command_platform_gateway_websocket_queued_frames") == 0.0
    assert metrics.get("command_platform_gateway_websocket_sender_tasks") == 1.0
    assert metrics.get("command_platform_gateway_websocket_max_queue_depth") == 0.0

    hub.publish(DEVICE_EVENT)
    await _wait_sent(websocket, 2)
    assert metrics.get("command_platform_gateway_websocket_queued_frames") == 0.0
    assert metrics.get("command_platform_gateway_websocket_max_queue_depth") == 1.0

    websocket.disconnect.set()
    await asyncio.wait_for(task, timeout=2.0)
    assert metrics.get("command_platform_gateway_websocket_connections") == 0.0
    assert metrics.get("command_platform_gateway_websocket_queued_frames") == 0.0
    assert metrics.get("command_platform_gateway_websocket_sender_tasks") == 0.0
    assert metrics.get("command_platform_gateway_websocket_max_queue_depth") == 1.0


@pytest.mark.asyncio
async def test_websocket_hub_queue_metrics_are_bounded_and_reset_on_overflow() -> None:
    """Queue depth metrics expose bounded pressure and return to zero on isolation."""
    metrics = MetricsRegistry()
    hub = WebSocketHub(queue_capacity=2, metrics=metrics)
    websocket = FakeWebSocket(pause_after=1)
    task = asyncio.create_task(hub.serve(websocket))
    await _wait_sent(websocket, 1)

    hub.publish(DEVICE_EVENT)
    await asyncio.wait_for(websocket.paused_started.wait(), timeout=2.0)
    hub.publish(DEVICE_EVENT)
    hub.publish(DEVICE_EVENT)
    assert metrics.get("command_platform_gateway_websocket_connections") == 1.0
    assert metrics.get("command_platform_gateway_websocket_queued_frames") == 2.0
    assert metrics.get("command_platform_gateway_websocket_sender_tasks") == 1.0
    assert metrics.get("command_platform_gateway_websocket_max_queue_depth") == 2.0

    hub.publish(DEVICE_EVENT)
    await asyncio.wait_for(task, timeout=2.0)
    assert websocket.close_codes == [1013]
    assert metrics.get("command_platform_gateway_websocket_connections") == 0.0
    assert metrics.get("command_platform_gateway_websocket_queued_frames") == 0.0
    assert metrics.get("command_platform_gateway_websocket_sender_tasks") == 0.0
    assert metrics.get("command_platform_gateway_websocket_max_queue_depth") == 2.0


@pytest.mark.asyncio
async def test_hub_ready_first_threadsafe_publish_and_closed_no_recreate() -> None:
    """P6-04/W05: ready is first, cross-thread publish is safe, and close drops late events."""
    hub = WebSocketHub(queue_capacity=4)
    websocket = FakeWebSocket()
    serve_task = asyncio.create_task(hub.serve(websocket))
    await _wait_sent(websocket, 1)

    assert websocket.accepted
    assert hub.connection_count == 1
    assert json.loads(websocket.sent[0]) == {"type": "ready", "data": {}}

    publisher_thread = threading.Thread(
        target=hub.publish,
        args=(DEVICE_EVENT,),
    )
    publisher_thread.start()
    publisher_thread.join()
    await _wait_sent(websocket, 2)
    assert json.loads(websocket.sent[1]) == RAW_EVENTS[1]

    hub.publish(TASK_EVENT)
    await _wait_sent(websocket, 3)
    assert json.loads(websocket.sent[2]) == RAW_EVENTS[2]

    await asyncio.wait_for(hub.close(), timeout=2.0)
    await asyncio.wait_for(serve_task, timeout=2.0)
    assert hub.is_closed
    assert hub.connection_count == 0
    assert websocket.close_codes == [1001]
    await hub.close()

    late_thread = threading.Thread(
        target=hub.publish,
        args=(TASK_TERMINAL_EVENT,),
    )
    late_thread.start()
    late_thread.join()
    await asyncio.sleep(0)
    assert len(websocket.sent) == 3
    assert hub.connection_count == 0

    late_websocket = FakeWebSocket()
    await hub.serve(late_websocket)
    assert not late_websocket.accepted
    assert late_websocket.close_codes == [1013]


@pytest.mark.asyncio
async def test_slow_connection_overflow_isolates_fast_connection_and_keeps_http_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P6-04/W08: only the full slow connection closes; fast events and HTTP continue."""
    platform = _EventPlatform()
    factory = _EventPlatformFactory(platform)
    monkeypatch.setattr("web_gateway.runtime.PlatformClient", factory)
    app = create_app(_config(queue_capacity=2))
    fast_task: asyncio.Task[None] | None = None
    slow_task: asyncio.Task[None] | None = None

    async with app.router.lifespan_context(app):
        runtime = app.state.runtime
        hub = runtime.event_hub
        assert hub is not None
        assert len(factory.event_consumers) == 1
        publish = factory.event_consumers[0]
        assert publish is not None

        fast = FakeWebSocket(events=platform.events)
        slow = FakeWebSocket(pause_after=1, events=platform.events)
        fast_task = asyncio.create_task(hub.serve(fast))
        slow_task = asyncio.create_task(hub.serve(slow))
        await _wait_sent(fast, 1)
        await _wait_sent(slow, 1)
        assert json.loads(fast.sent[0])["type"] == "ready"
        assert json.loads(slow.sent[0])["type"] == "ready"

        publish(DEVICE_EVENT)
        await _wait_sent(fast, 2)
        await asyncio.wait_for(slow.paused_started.wait(), timeout=2.0)

        for expected_fast_count in (3, 4, 5):
            publish(DEVICE_EVENT)
            await _wait_sent(fast, expected_fast_count)

        await asyncio.wait_for(slow_task, timeout=2.0)
        assert slow.close_codes == [1013]
        assert hub.connection_count == 1
        assert not fast_task.done()

        publish(DEVICE_EVENT)
        await _wait_sent(fast, 6)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://gateway.test",
        ) as client:
            response = await client.get("/api/v1/frames")
            assert response.status_code == 200

    assert fast_task is not None and fast_task.done()
    assert fast.close_codes == [1001]
    assert platform.closed
    assert platform.events.index("websocket.close:1001") < platform.events.index("platform.close")


@pytest.mark.asyncio
async def test_hub_handles_accept_and_send_failures_and_reserves_ready_slot() -> None:
    """P6-04: handshake/send failures clean up; ready reserves one bounded-queue slot."""

    class _AcceptFailure(FakeWebSocket):
        async def accept(self) -> None:
            raise RuntimeError("accept failed")

    class _SendFailure(FakeWebSocket):
        async def send_text(self, data: str) -> None:
            del data
            raise RuntimeError("send failed")

    accept_hub = WebSocketHub(queue_capacity=2)
    await accept_hub.serve(_AcceptFailure())
    assert accept_hub.connection_count == 0
    await accept_hub.close()

    send_hub = WebSocketHub(queue_capacity=2)
    send_failure = _SendFailure()
    await asyncio.wait_for(send_hub.serve(send_failure), timeout=2.0)
    assert send_hub.connection_count == 0
    assert send_failure.close_codes == [1011]
    await send_hub.close()

    reserve_hub = WebSocketHub(queue_capacity=2)
    reserved = FakeWebSocket(pause_after=0)
    reserve_task = asyncio.create_task(reserve_hub.serve(reserved))
    await asyncio.wait_for(reserved.paused_started.wait(), timeout=2.0)
    reserve_hub.publish(DEVICE_EVENT)
    reserve_hub.publish(DEVICE_EVENT)
    reserve_hub.publish(DEVICE_EVENT)
    assert reserve_hub.connection_count == 1
    assert reserved.close_codes == []

    reserved.send_gate.set()
    await _wait_sent(reserved, 3)
    await asyncio.sleep(0)
    assert len(reserved.sent) == 3
    await reserve_hub.close()
    await asyncio.wait_for(reserve_task, timeout=2.0)
    assert reserved.close_codes == [1001]


@pytest.mark.asyncio
async def test_sdk_subscription_callback_from_foreign_thread_is_threadsafe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P6-04: an off-loop subscription callback only schedules work onto the owning loop."""
    hub = WebSocketHub(queue_capacity=4)
    websocket = FakeWebSocket()
    serve_task = asyncio.create_task(hub.serve(websocket))
    await _wait_sent(websocket, 1)

    session = FakeSession()
    node = FakeNode("unused", session)

    def create_node(name: str, active_session: object) -> FakeNode:
        node.name = name
        node.session = active_session
        return node

    monkeypatch.setattr(platform_client_module, "Node", create_node)
    platform = await PlatformClient.start(
        _config(),
        session=cast(Any, session),
        event_consumer=hub.publish,
    )
    state = make_device_state(
        "UAV-001",
        connected=False,
        with_orientation=False,
    )
    callback_thread = threading.Thread(
        target=node.subscriptions[0].callback,
        args=(state,),
    )
    callback_thread.start()
    callback_thread.join()

    await _wait_sent(websocket, 2)
    payload = json.loads(websocket.sent[1])
    assert payload["type"] == "device.state"
    assert payload["data"]["device_id"] == "UAV-001"
    assert payload["data"]["connected"] is False
    assert "orientation" not in payload["data"]["pose"]

    await platform.close()
    await hub.close()
    await asyncio.wait_for(serve_task, timeout=2.0)


@pytest.mark.asyncio
async def test_websocket_route_two_pages_broadcast_and_survive_one_disconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P6-04/W08: two browser pages receive ready/events; one disconnect leaves the other."""
    platform = _EventPlatform()
    factory = _EventPlatformFactory(platform)
    monkeypatch.setattr("web_gateway.runtime.PlatformClient", factory)
    app = create_app(_config(queue_capacity=4))

    unready_websocket = await _open_websocket(
        create_app(_config()),
        "/api/v1/events",
    )
    close = await unready_websocket.receive()
    assert close["type"] == "websocket.close"
    assert close["code"] == 1013
    await asyncio.wait_for(unready_websocket.task, timeout=2.0)

    async with app.router.lifespan_context(app):
        assert len(factory.event_consumers) == 1
        publish = factory.event_consumers[0]
        assert publish is not None

        first_page = await _open_websocket(app, "/api/v1/events")
        try:
            assert (await first_page.receive())["type"] == "websocket.accept"
            assert await first_page.receive_json() == {"type": "ready", "data": {}}

            second_page = await _open_websocket(app, "/api/v1/events")
            try:
                assert (await second_page.receive())["type"] == "websocket.accept"
                assert await second_page.receive_json() == {
                    "type": "ready",
                    "data": {},
                }

                publish(DEVICE_EVENT)
                assert await first_page.receive_json() == RAW_EVENTS[1]
                assert await second_page.receive_json() == RAW_EVENTS[1]

                publish(TASK_EVENT)
                assert await first_page.receive_json() == RAW_EVENTS[2]
                assert await second_page.receive_json() == RAW_EVENTS[2]
            finally:
                await second_page.close()

            publish(TASK_TERMINAL_EVENT)
            assert await first_page.receive_json() == RAW_EVENTS[3]
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://gateway.test",
            ) as client:
                response = await client.get("/api/v1/frames")
                assert response.status_code == 200
        finally:
            await first_page.close()

    assert platform.closed
