"""Test-only Uvicorn Gateway wrapper with WebSocket queue metrics."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import uvicorn

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import web_gateway.runtime as runtime_module
from command_platform.resources.v1 import resource_pb2
from command_platform_sdk import ServiceUnavailableError
from web_gateway.app import create_app
from web_gateway.config import load_gateway_config
from web_gateway.events import PublishedEvent, WebSocketHub, WebSocketLike
from web_gateway.models import TaskStateEvent
from web_gateway.platform_client import PlatformClient

_TERMINAL_TASK_STATUSES = frozenset({"SUCCEEDED", "FAILED", "CANCELED", "UNKNOWN"})


@dataclass(slots=True)
class _GatewayFaultState:
    """Test-only state shared by the WebSocket hub and platform client."""

    control_dir: Path
    faults: bool
    sdk_subscription_count: int | None = None
    dropped_terminal_task_ids: list[str] = field(default_factory=list[str])
    resource_failures: list[str] = field(default_factory=list[str])
    slow_connections_opened: int = 0
    slow_connections_closed: int = 0
    overflow_connections: int = 0
    slow_sender_pause_events: int = 0
    slow_close_codes: list[int] = field(default_factory=list[int])


def _atomic_write_json(path: Path, payload: dict[str, object]) -> None:
    rendered = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(rendered, encoding="utf-8")
    temporary.replace(path)


class _PausableWebSocket:
    """Pause only one test-marked connection's sender without blocking other clients."""

    def __init__(
        self,
        inner: WebSocketLike,
        *,
        pause_file: Path,
        paused_marker: Path,
        state: _GatewayFaultState,
        on_change: Callable[[], None],
    ) -> None:
        self._inner = inner
        self._pause_file = pause_file
        self._paused_marker = paused_marker
        self._state = state
        self._on_change = on_change
        self._send_count = 0

    async def accept(self) -> None:
        await self._inner.accept()

    async def receive(self) -> object:
        return await self._inner.receive()

    async def send_text(self, data: str) -> None:
        self._send_count += 1
        if self._send_count > 1:
            if self._pause_file.is_file() and self._state.slow_sender_pause_events == 0:
                self._state.slow_sender_pause_events += 1
                _atomic_write_json(
                    self._paused_marker,
                    {
                        "pid": os.getpid(),
                        "connection": "phase7-slow",
                    },
                )
                self._on_change()
            while self._pause_file.is_file():
                await asyncio.sleep(0.01)
        await self._inner.send_text(data)

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self._state.slow_close_codes.append(int(code))
        await self._inner.close(code=code, reason=reason)


def _make_metered_hub(
    report_path: Path,
    fault_state: _GatewayFaultState,
) -> type[WebSocketHub]:
    class MeteredWebSocketHub(WebSocketHub):
        """Record bounded queue depth, connection lifecycle, and test faults."""

        def __init__(self, *, queue_capacity: int) -> None:
            super().__init__(queue_capacity=queue_capacity)
            self._metrics_path = report_path
            self._fault_state = fault_state
            self._connections_opened = 0
            self._broadcast_events = 0
            self._max_queue_depth = 0
            self._last_payload: dict[str, object] | None = None
            self._sampler = asyncio.create_task(
                self._sample_loop(),
                name="phase6-gateway-metrics-sampler",
            )
            self._write_metrics()

        def _snapshot(self) -> dict[str, object]:
            raw = cast(Any, self)
            connections = list(raw._connections)
            depth = max(
                (int(connection.queue.qsize()) for connection in connections),
                default=0,
            )
            open_senders = sum(
                1
                for connection in connections
                if connection.sender_task is not None and not connection.sender_task.done()
            )
            queued_frames = sum(int(connection.queue.qsize()) for connection in connections)
            self._max_queue_depth = max(self._max_queue_depth, depth)
            return {
                "pid": os.getpid(),
                "queue_capacity": int(raw._queue_capacity),
                "connections_opened": self._connections_opened,
                "active_connections": len(connections),
                "open_sender_tasks": open_senders,
                "queued_frames": queued_frames,
                "broadcast_events": self._broadcast_events,
                "max_queue_depth": self._max_queue_depth,
                "is_closed": self.is_closed,
                "sdk_subscription_count": self._fault_state.sdk_subscription_count,
                "dropped_terminal_task_ids": list(self._fault_state.dropped_terminal_task_ids),
                "resource_failures": list(self._fault_state.resource_failures),
                "slow_connections_opened": self._fault_state.slow_connections_opened,
                "slow_connections_closed": self._fault_state.slow_connections_closed,
                "overflow_connections": self._fault_state.overflow_connections,
                "slow_sender_pause_events": self._fault_state.slow_sender_pause_events,
                "slow_close_codes": list(self._fault_state.slow_close_codes),
            }

        def _write_metrics(self) -> None:
            payload = self._snapshot()
            if payload == self._last_payload:
                return
            self._last_payload = payload
            _atomic_write_json(
                self._metrics_path,
                payload,
            )

        async def _sample_loop(self) -> None:
            try:
                while True:
                    self._write_metrics()
                    await asyncio.sleep(0.02)
            except asyncio.CancelledError:
                return

        async def serve(self, websocket: WebSocketLike) -> None:
            self._connections_opened += 1
            served: WebSocketLike = websocket
            slow = False
            if self._fault_state.faults:
                marker = self._fault_state.control_dir / "mark-next-slow.json"
                try:
                    marker.unlink()
                except FileNotFoundError:
                    pass
                else:
                    slow = True
                    self._fault_state.slow_connections_opened += 1
                    served = _PausableWebSocket(
                        websocket,
                        pause_file=self._fault_state.control_dir / "pause-slow-sender.json",
                        paused_marker=self._fault_state.control_dir / "slow-sender-paused.json",
                        state=self._fault_state,
                        on_change=self._write_metrics,
                    )
            self._write_metrics()
            try:
                await super().serve(served)
            finally:
                if slow:
                    self._fault_state.slow_connections_closed += 1
                self._write_metrics()

        def publish(self, event: PublishedEvent) -> None:
            if (
                self._fault_state.faults
                and isinstance(event, TaskStateEvent)
                and event.data.status in _TERMINAL_TASK_STATUSES
            ):
                marker = self._fault_state.control_dir / f"drop-terminal-{event.data.task_id}.json"
                try:
                    marker.unlink()
                except FileNotFoundError:
                    pass
                else:
                    self._fault_state.dropped_terminal_task_ids.append(event.data.task_id)
                    return
            super().publish(event)

        def _publish_on_loop(self, event: PublishedEvent) -> None:
            super()._publish_on_loop(event)
            self._broadcast_events += 1
            self._write_metrics()

        def _overflow_connection(self, connection: Any) -> None:
            queue = getattr(connection, "queue", None)
            if queue is not None:
                self._max_queue_depth = max(
                    self._max_queue_depth,
                    int(queue.qsize()),
                )
            self._fault_state.overflow_connections += 1
            super()._overflow_connection(connection)
            self._write_metrics()

        async def close(self) -> None:
            self._sampler.cancel()
            await asyncio.gather(self._sampler, return_exceptions=True)
            await super().close()
            self._write_metrics()

    return MeteredWebSocketHub


def _make_fault_injecting_platform_client(
    fault_state: _GatewayFaultState,
) -> type[PlatformClient]:
    class FaultInjectingPlatformClient(PlatformClient):
        """Inject one selected resource read failure without changing production code."""

        async def get_resource(
            self,
            resource: resource_pb2.ResourceKey,
            *,
            timeout: float,
        ) -> resource_pb2.GetResponse:
            fault_state.sdk_subscription_count = len(self.subscription_uids)
            if fault_state.faults:
                marker = fault_state.control_dir / f"fail-resource-{resource.resource_id}-once.json"
                try:
                    marker.unlink()
                except FileNotFoundError:
                    pass
                else:
                    fault_state.resource_failures.append(resource.resource_id)
                    raise ServiceUnavailableError()
            return await super().get_resource(resource, timeout=timeout)

    return FaultInjectingPlatformClient


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--metrics", type=Path, required=True)
    parser.add_argument("--faults", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    config_path = cast(Path, args.config)
    metrics_path = cast(Path, args.metrics)
    metrics_path.parent.mkdir(parents=True, exist_ok=True)
    config = load_gateway_config(config_path)
    fault_state = _GatewayFaultState(
        control_dir=metrics_path.parent,
        faults=bool(args.faults),
    )
    cast(Any, runtime_module).WebSocketHub = _make_metered_hub(
        metrics_path,
        fault_state,
    )
    cast(Any, runtime_module).PlatformClient = _make_fault_injecting_platform_client(fault_state)
    app = create_app(config)
    uvicorn.run(
        app,
        host=cast(str, args.host),
        port=cast(int, args.port),
        log_level="info",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
