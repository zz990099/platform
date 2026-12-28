"""Test-only Uvicorn Gateway wrapper with WebSocket queue metrics."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any, cast

import uvicorn

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import web_gateway.runtime as runtime_module
from web_gateway.app import create_app
from web_gateway.config import load_gateway_config
from web_gateway.events import PublishedEvent, WebSocketHub, WebSocketLike


def _atomic_write_json(path: Path, payload: dict[str, object]) -> None:
    rendered = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(rendered, encoding="utf-8")
    temporary.replace(path)


def _make_metered_hub(report_path: Path) -> type[WebSocketHub]:
    class MeteredWebSocketHub(WebSocketHub):
        """Record bounded queue depth and connection lifecycle without a public API."""

        def __init__(self, *, queue_capacity: int) -> None:
            super().__init__(queue_capacity=queue_capacity)
            self._metrics_path = report_path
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
            self._max_queue_depth = max(self._max_queue_depth, depth)
            return {
                "pid": os.getpid(),
                "queue_capacity": int(raw._queue_capacity),
                "connections_opened": self._connections_opened,
                "active_connections": len(connections),
                "broadcast_events": self._broadcast_events,
                "max_queue_depth": self._max_queue_depth,
                "is_closed": self.is_closed,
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
            self._write_metrics()
            try:
                await super().serve(websocket)
            finally:
                self._write_metrics()

        def _publish_on_loop(self, event: PublishedEvent) -> None:
            super()._publish_on_loop(event)
            self._broadcast_events += 1
            self._write_metrics()

        async def close(self) -> None:
            self._sampler.cancel()
            await asyncio.gather(self._sampler, return_exceptions=True)
            await super().close()
            self._write_metrics()

    return MeteredWebSocketHub


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--metrics", type=Path, required=True)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    config_path = cast(Path, args.config)
    metrics_path = cast(Path, args.metrics)
    metrics_path.parent.mkdir(parents=True, exist_ok=True)
    config = load_gateway_config(config_path)
    cast(Any, runtime_module).WebSocketHub = _make_metered_hub(metrics_path)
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
