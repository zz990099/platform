"""Gateway lifespan runtime, request gate, and graceful shutdown."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from web_gateway.codec import MessageCodec
from web_gateway.config import GatewayConfig
from web_gateway.devices import DeviceSnapshotService
from web_gateway.errors import GatewayHttpError
from web_gateway.events import WebSocketHub
from web_gateway.models import FramesResponse
from web_gateway.platform_client import PlatformClient
from web_gateway.tasks import TaskService


class GatewayRuntime:
    """Own the Gateway platform client, task/device services, and event hub."""

    def __init__(self, config: GatewayConfig, codec: MessageCodec) -> None:
        self._config = config
        self._codec = codec
        self._platform: PlatformClient | None = None
        self._device_service: DeviceSnapshotService | None = None
        self._task_service: TaskService | None = None
        self._event_hub: WebSocketHub | None = None
        self._inflight: set[asyncio.Task[object]] = set()
        self._accepting = False
        self._started = False
        self._closed = False

    @property
    def config(self) -> GatewayConfig:
        """Return the validated immutable Gateway configuration."""
        return self._config

    @property
    def codec(self) -> MessageCodec:
        """Return the shared strict message codec."""
        return self._codec

    @property
    def platform(self) -> PlatformClient | None:
        """Return the lifespan-scoped platform client after startup."""
        return self._platform

    @property
    def device_service(self) -> DeviceSnapshotService | None:
        """Return the lifespan-scoped device snapshot service."""
        return self._device_service

    @property
    def task_service(self) -> TaskService | None:
        """Return the lifespan-scoped task service."""
        return self._task_service

    @property
    def event_hub(self) -> WebSocketHub | None:
        """Return the lifespan-scoped WebSocket event hub."""
        return self._event_hub

    @property
    def accepting(self) -> bool:
        """Return whether new HTTP requests are currently admitted."""
        return self._accepting

    @property
    def in_flight_count(self) -> int:
        """Return the number of tracked local HTTP request tasks."""
        return len(self._inflight)

    def frames_response(self) -> FramesResponse:
        """Return a fresh validated copy of the static frame response."""
        return self._config.frames_response()

    async def start(self) -> None:
        """Create platform entities and enable request admission."""
        if self._started or self._closed:
            raise RuntimeError("gateway runtime can only start once")
        self._started = True
        hub: WebSocketHub | None = None
        try:
            hub = WebSocketHub(
                queue_capacity=self._config.websocket.queue_capacity,
            )
            platform = await PlatformClient.start(
                self._config,
                codec=self._codec,
                event_consumer=hub.publish,
            )
            try:
                device_service = DeviceSnapshotService(
                    platform,
                    self._codec,
                    site_id=self._config.site_id,
                    config=self._config.device_queries,
                )
                task_service = TaskService(platform, self._codec)
            except BaseException:
                await platform.close()
                raise
        except BaseException:
            if hub is not None:
                await hub.close()
            self._closed = True
            raise
        self._platform = platform
        self._device_service = device_service
        self._task_service = task_service
        self._event_hub = hub
        self._accepting = True

    @asynccontextmanager
    async def track_request(self) -> AsyncGenerator[None]:
        """Admit one HTTP task until it completes or shutdown reclaims it."""
        if not self._accepting:
            raise GatewayHttpError(
                503,
                "SERVER_CLOSING",
                "gateway is not accepting new requests",
            )
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("request tracking requires an asyncio task")
        self._inflight.add(task)
        try:
            yield
        finally:
            self._inflight.discard(task)

    async def close(self) -> None:
        """Stop admission, close WebSockets, reclaim HTTP tasks, then close entities."""
        if self._closed:
            return
        self._closed = True
        self._accepting = False
        hub = self._event_hub
        self._event_hub = None
        try:
            if hub is not None:
                await hub.close()
        finally:
            current = asyncio.current_task()
            pending = [task for task in self._inflight if task is not current and not task.done()]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            self._inflight.clear()
            platform = self._platform
            self._platform = None
            self._device_service = None
            self._task_service = None
            if platform is not None:
                await platform.close()


__all__ = ["GatewayRuntime"]
