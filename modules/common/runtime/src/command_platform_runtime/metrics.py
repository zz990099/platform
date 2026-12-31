"""Minimal thread-safe Prometheus text metrics and a loopback scrape server."""

from __future__ import annotations

import asyncio
import math
import re
import threading
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Self

_METRIC_NAME = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*$")
_LABEL_NAME = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})
_MAX_HEADER_BYTES = 8192
_REQUEST_TIMEOUT_S = 2.0


class MetricKind(StrEnum):
    """Supported Prometheus metric types."""

    COUNTER = "counter"
    GAUGE = "gauge"


def _validate_metric_name(name: object) -> str:
    if not isinstance(name, str) or not _METRIC_NAME.fullmatch(name):
        raise ValueError("metric name must be a valid Prometheus metric name")
    return name


def _normalize_labels(labels: Mapping[str, object] | None) -> tuple[tuple[str, str], ...]:
    if labels is None:
        return ()
    items: list[tuple[str, str]] = []
    for raw_name, raw_value in labels.items():
        if not _LABEL_NAME.fullmatch(raw_name):
            raise ValueError("label name must be a valid Prometheus label name")
        if raw_name in {"__name__", "__reserved"}:
            raise ValueError("label name is reserved")
        value = str(raw_value)
        if "\n" in value or "\r" in value:
            raise ValueError("label values must not contain line breaks")
        items.append((raw_name, value))
    items.sort(key=lambda item: item[0])
    return tuple(items)


def _escape_help(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n")


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _format_number(value: float) -> str:
    if not math.isfinite(value):
        raise ValueError("metric values must be finite")
    if value == 0.0:
        return "0"
    return format(value, ".15g")


def _require_metric_value(value: object, *, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{label} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{label} must be a finite number")
    return result


@dataclass(slots=True)
class _Metric:
    kind: MetricKind
    help: str
    values: dict[tuple[tuple[str, str], ...], float] = field(
        default_factory=dict[tuple[tuple[str, str], ...], float]
    )


class MetricsRegistry:
    """Thread-safe counters and gauges rendered in Prometheus text format."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._metrics: dict[str, _Metric] = {}

    def inc(
        self,
        name: str,
        *,
        help: str,
        labels: Mapping[str, object] | None = None,
        amount: float = 1.0,
    ) -> float:
        """Increment one counter series by a non-negative finite amount."""
        metric_name = _validate_metric_name(name)
        normalized_help = _require_help(help)
        normalized_labels = _normalize_labels(labels)
        increment = _require_metric_value(amount, label="amount")
        if increment < 0.0:
            raise ValueError("counter increment must be non-negative")
        with self._lock:
            metric = self._metric(metric_name, MetricKind.COUNTER, normalized_help)
            current = metric.values.get(normalized_labels, 0.0) + increment
            metric.values[normalized_labels] = current
            return current

    def set(
        self,
        name: str,
        value: float,
        *,
        help: str,
        labels: Mapping[str, object] | None = None,
    ) -> float:
        """Set one gauge series to a finite value."""
        metric_name = _validate_metric_name(name)
        normalized_help = _require_help(help)
        normalized_labels = _normalize_labels(labels)
        resolved = _require_metric_value(value, label="value")
        with self._lock:
            metric = self._metric(metric_name, MetricKind.GAUGE, normalized_help)
            metric.values[normalized_labels] = resolved
            return resolved

    def get(
        self,
        name: str,
        *,
        labels: Mapping[str, object] | None = None,
    ) -> float | None:
        """Return one current value for tests and diagnostics."""
        normalized_labels = _normalize_labels(labels)
        with self._lock:
            metric = self._metrics.get(name)
            if metric is None:
                return None
            return metric.values.get(normalized_labels)

    def clear(self) -> None:
        """Remove all metric series from this registry."""
        with self._lock:
            self._metrics.clear()

    def render(self) -> str:
        """Render all series in deterministic Prometheus text exposition format."""
        with self._lock:
            snapshot = {
                name: _Metric(
                    kind=metric.kind,
                    help=metric.help,
                    values=dict(metric.values),
                )
                for name, metric in self._metrics.items()
            }
        lines: list[str] = []
        for name in sorted(snapshot):
            metric = snapshot[name]
            lines.append(f"# HELP {name} {_escape_help(metric.help)}")
            lines.append(f"# TYPE {name} {metric.kind.value}")
            for labels, value in sorted(metric.values.items(), key=lambda item: item[0]):
                rendered_value = _format_number(value)
                if not labels:
                    lines.append(f"{name} {rendered_value}")
                    continue
                rendered_labels = ",".join(
                    f'{label_name}="{_escape_label(label_value)}"'
                    for label_name, label_value in labels
                )
                lines.append(f"{name}{{{rendered_labels}}} {rendered_value}")
        return "\n".join(lines) + ("\n" if lines else "")

    def _metric(self, name: str, kind: MetricKind, help_text: str) -> _Metric:
        existing = self._metrics.get(name)
        if existing is not None:
            if existing.kind is not kind:
                raise ValueError(f"metric {name!r} was already registered with another type")
            if existing.help != help_text:
                raise ValueError(f"metric {name!r} has conflicting help text")
            return existing
        created = _Metric(kind=kind, help=help_text)
        self._metrics[name] = created
        return created


def _require_help(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("metric help must be a non-empty string")
    return value.strip()


PROCESS_METRICS = MetricsRegistry()


class MetricsServer:
    """Serve one registry on a loopback-only internal HTTP endpoint."""

    def __init__(
        self,
        registry: MetricsRegistry,
        *,
        host: str = "127.0.0.1",
        port: object = 0,
        path: str = "/metrics",
    ) -> None:
        if host not in _LOOPBACK_HOSTS:
            raise ValueError("metrics server host must be a loopback address")
        if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
            raise ValueError("metrics server port must be between 0 and 65535")
        if not path.startswith("/") or path == "/":
            raise ValueError("metrics server path must start with '/'")
        if "\n" in path or "\r" in path or " " in path:
            raise ValueError("metrics server path must not contain whitespace")
        self._registry = registry
        self._host = host
        self._requested_port = int(port)
        self._path = path
        self._server: asyncio.AbstractServer | None = None
        self._bound_port: int | None = None
        self._closed = False

    @property
    def host(self) -> str:
        """Return the validated loopback bind address."""
        return self._host

    @property
    def port(self) -> int:
        """Return the actual bound port after start."""
        if self._bound_port is None:
            raise RuntimeError("metrics server is not started")
        return self._bound_port

    @property
    def is_closed(self) -> bool:
        """Return whether this server has been closed."""
        return self._closed

    @classmethod
    async def start(
        cls,
        registry: MetricsRegistry,
        *,
        host: str = "127.0.0.1",
        port: object = 0,
        path: str = "/metrics",
    ) -> Self:
        """Bind and start serving on the current event loop."""
        instance = cls(registry, host=host, port=port, path=path)
        server = await asyncio.start_server(
            instance._handle_client,
            host=host,
            port=instance._requested_port,
        )
        sockets = server.sockets
        if not sockets:
            server.close()
            await server.wait_closed()
            raise RuntimeError("metrics server did not expose a listening socket")
        instance._server = server
        instance._bound_port = int(sockets[0].getsockname()[1])
        return instance

    async def close(self) -> None:
        """Stop accepting connections and wait for the listener to close."""
        if self._closed:
            return
        self._closed = True
        server = self._server
        self._server = None
        if server is not None:
            server.close()
            await server.wait_closed()

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            try:
                raw = await asyncio.wait_for(
                    reader.readuntil(b"\r\n\r\n"),
                    timeout=_REQUEST_TIMEOUT_S,
                )
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
                await self._respond(writer, 400, "Bad Request", "text/plain; charset=utf-8")
                return
            if len(raw) > _MAX_HEADER_BYTES:
                await self._respond(writer, 431, "Request Header Fields Too Large")
                return
            first_line = raw.split(b"\r\n", 1)[0]
            try:
                text = first_line.decode("ascii")
            except UnicodeDecodeError:
                await self._respond(writer, 400, "Bad Request")
                return
            parts = text.split(" ")
            if len(parts) != 3 or not parts[2].startswith("HTTP/"):
                await self._respond(writer, 400, "Bad Request")
                return
            method, target, _version = parts
            if method != "GET":
                await self._respond(writer, 405, "Method Not Allowed")
                return
            if target != self._path:
                await self._respond(writer, 404, "Not Found")
                return
            await self._respond(
                writer,
                200,
                "OK",
                "text/plain; version=0.0.4; charset=utf-8",
                self._registry.render(),
            )
        except (ConnectionError, OSError):
            return
        finally:
            writer.close()
            with suppress(ConnectionError, OSError):
                await writer.wait_closed()

    @staticmethod
    async def _respond(
        writer: asyncio.StreamWriter,
        status: int,
        reason: str,
        content_type: str = "text/plain; charset=utf-8",
        body: str = "",
    ) -> None:
        payload = body.encode("utf-8")
        headers = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(payload)}\r\n"
            "Connection: close\r\n"
            "\r\n"
        ).encode("ascii")
        writer.write(headers)
        if payload:
            writer.write(payload)
        await writer.drain()


__all__ = [
    "PROCESS_METRICS",
    "MetricKind",
    "MetricsRegistry",
    "MetricsServer",
]
