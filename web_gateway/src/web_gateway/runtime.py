"""Gateway lifespan runtime, request gate, and graceful shutdown."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager

from command_platform_runtime import (
    PROCESS_METRICS,
    ControlDecision,
    LocalCommand,
    MetricsRegistry,
    MetricsServer,
    SiteAdmissionGate,
    SiteControlStore,
    SiteControlWatcher,
)
from web_gateway.codec import MessageCodec
from web_gateway.config import GatewayConfig
from web_gateway.devices import DeviceSnapshotService
from web_gateway.errors import GatewayHttpError
from web_gateway.events import WebSocketHub
from web_gateway.models import FramesResponse
from web_gateway.platform_client import PlatformClient
from web_gateway.tasks import TaskService

_LOGGER = logging.getLogger(__name__)


class GatewayRuntime:
    """Own the Gateway platform client, task/device services, and event hub."""

    def __init__(
        self,
        config: GatewayConfig,
        codec: MessageCodec,
        *,
        site_admission: SiteAdmissionGate | None = None,
        site_control: SiteControlStore | None = None,
        metrics: MetricsRegistry | None = None,
        metrics_port: int | None = None,
        on_control_shutdown: Callable[[], None] | None = None,
    ) -> None:
        self._config = config
        self._codec = codec
        self._site_admission = site_admission
        self._site_control = site_control
        self._metrics = metrics
        self._metrics_port = metrics_port
        self._on_control_shutdown = on_control_shutdown
        self._metrics_server: MetricsServer | None = None
        self._control_task: asyncio.Task[None] | None = None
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
    def site_admission(self) -> SiteAdmissionGate | None:
        """Return the optional local site admission gate."""
        return self._site_admission

    @property
    def site_state(self) -> str:
        """Return the latest local site state name for diagnostics."""
        if self._site_admission is None or self._site_admission.snapshot is None:
            return "UNKNOWN"
        return self._site_admission.snapshot.state.value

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
            if self._metrics_port is not None:
                metrics = self._metrics if self._metrics is not None else PROCESS_METRICS
                self._metrics = metrics
                self._metrics_server = await MetricsServer.start(
                    metrics,
                    port=self._metrics_port,
                )
            hub = (
                WebSocketHub(queue_capacity=self._config.websocket.queue_capacity)
                if self._metrics is None
                else WebSocketHub(
                    queue_capacity=self._config.websocket.queue_capacity,
                    metrics=self._metrics,
                )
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
                    metrics=self._metrics,
                )
                task_service = TaskService(
                    platform,
                    self._codec,
                    admission=self._site_admission,
                    metrics=self._metrics,
                )
            except BaseException:
                await platform.close()
                raise
        except BaseException:
            if hub is not None:
                await hub.close()
            if self._metrics_server is not None:
                await self._metrics_server.close()
                self._metrics_server = None
            self._closed = True
            raise
        self._platform = platform
        self._device_service = device_service
        self._task_service = task_service
        self._event_hub = hub
        self._accepting = True
        if self._site_control is not None:
            self._control_task = asyncio.create_task(
                self._run_site_control(),
                name="gateway-site-control",
            )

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
        current = asyncio.current_task()
        control_task = self._control_task
        self._control_task = None
        if control_task is not None and control_task is not current and not control_task.done():
            control_task.cancel()
            await asyncio.gather(control_task, return_exceptions=True)
        hub = self._event_hub
        self._event_hub = None
        try:
            if hub is not None:
                await hub.close()
        finally:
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
            metrics_server = self._metrics_server
            self._metrics_server = None
            if metrics_server is not None:
                await metrics_server.close()

    async def _run_site_control(self) -> None:
        store = self._site_control
        site_admission = self._site_admission
        if store is None or site_admission is None:
            return

        def status_factory() -> dict[str, object]:
            snapshot = site_admission.snapshot
            hub = self._event_hub
            return {
                "pid": os.getpid(),
                "accepting_http": self._accepting,
                "site_accepting": site_admission.accepting,
                "site_state": "UNKNOWN" if snapshot is None else snapshot.state.value,
                "site_reason": "" if snapshot is None else snapshot.reason,
                "in_flight": self._inflight_count(),
                "websocket_connections": 0 if hub is None else hub.connection_count,
                "closed": self._closed,
            }

        async def handle_command(command: LocalCommand) -> ControlDecision:
            if command.command != "close":
                return ControlDecision(False, "UNSUPPORTED_COMMAND")
            if self._inflight_count() > 0:
                return ControlDecision(
                    False,
                    "ACTIVE_REQUESTS",
                    {"in_flight": self._inflight_count()},
                )
            await self.close()
            return ControlDecision(True, "CLOSED")

        watcher = SiteControlWatcher(
            store,
            "web-gateway",
            gate=site_admission,
            status_factory=status_factory,
            command_handler=handle_command,
            expected_site_id=self._config.site_id,
            expected_router_endpoint=self._config.router_endpoint,
        )
        try:
            command = await watcher.run()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _LOGGER.error(
                "gateway site control loop failed",
                extra={
                    "event": "site_control_failed",
                    "reason": type(exc).__name__,
                },
            )
            return
        if command is not None:
            callback = self._on_control_shutdown
            if callable(callback):
                callback()

    def _inflight_count(self) -> int:
        return sum(1 for task in self._inflight if not task.done())


__all__ = ["GatewayRuntime"]
