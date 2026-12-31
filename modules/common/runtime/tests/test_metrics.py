"""Prometheus registry and loopback scrape server tests."""

from __future__ import annotations

import asyncio
import math

import pytest

from command_platform_runtime import PROCESS_METRICS, MetricsRegistry, MetricsServer

pytestmark = pytest.mark.unit


def test_registry_counts_gauges_labels_escaping_and_conflicts() -> None:
    registry = MetricsRegistry()
    assert registry.inc("requests_total", help="Request count", amount=2) == 2.0
    assert (
        registry.inc(
            "requests_total",
            help="Request count",
            labels={"outcome": 'ok"now', "service": "gate"},
        )
        == 1.0
    )
    registry.set("active_tasks", 3, help="Active tasks")
    registry.set("active_tasks", 0, help="Active tasks")
    assert registry.get("requests_total") == 2.0
    assert registry.get("active_tasks") == 0.0
    assert registry.get("missing") is None

    rendered = registry.render()
    assert "# HELP active_tasks Active tasks" in rendered
    assert "# TYPE active_tasks gauge" in rendered
    assert "active_tasks 0\n" in rendered
    assert 'requests_total{outcome="ok\\"now",service="gate"} 1\n' in rendered
    assert "requests_total 2\n" in rendered
    assert "# TYPE requests_total counter" in rendered

    with pytest.raises(ValueError, match="another type"):
        registry.set("requests_total", 1, help="Request count")
    with pytest.raises(ValueError, match="conflicting help"):
        registry.inc("requests_total", help="Different help")
    registry.clear()
    assert registry.render() == ""


@pytest.mark.parametrize(
    ("name", "help_text", "labels", "amount", "message"),
    [
        ("", "help", None, 1, "metric name"),
        ("9bad", "help", None, 1, "metric name"),
        ("ok", "", None, 1, "help"),
        ("ok", "help", {"bad-label": "x"}, 1, "label name"),
        ("ok", "help", {"line": "a\nb"}, 1, "line breaks"),
        ("ok", "help", {"__name__": "x"}, 1, "reserved"),
        ("ok", "help", None, -1, "non-negative"),
        ("ok", "help", None, math.nan, "finite"),
    ],
)
def test_registry_rejects_invalid_metrics(
    name: str,
    help_text: str,
    labels: dict[str, object] | None,
    amount: float,
    message: str,
) -> None:
    registry = MetricsRegistry()
    with pytest.raises((TypeError, ValueError), match=message):
        registry.inc(name, help=help_text, labels=labels, amount=amount)


def test_registry_rejects_non_numeric_and_nonfinite_gauge_values() -> None:
    registry = MetricsRegistry()
    with pytest.raises(TypeError, match="finite number"):
        registry.set("g", "1", help="Gauge")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="finite"):
        registry.set("g", math.inf, help="Gauge")
    with pytest.raises(TypeError, match="finite number"):
        registry.inc("c", help="Counter", amount=True)


@pytest.mark.asyncio
async def test_metrics_server_serves_loopback_endpoint_and_rejects_bad_requests() -> None:
    registry = MetricsRegistry()
    registry.inc(
        "events_total",
        help="Events\\line\nnext",
        labels={"outcome": "ok"},
    )
    server = await MetricsServer.start(registry, port=0)
    assert server.host == "127.0.0.1"
    assert server.port > 0
    assert not server.is_closed
    try:
        reader, writer = await asyncio.open_connection(server.host, server.port)
        writer.write(b"GET /metrics HTTP/1.1\r\nHost: localhost\r\n\r\n")
        await writer.drain()
        response = await reader.read()
        writer.close()
        await writer.wait_closed()
        assert response.startswith(b"HTTP/1.1 200 OK\r\n")
        assert b"Content-Type: text/plain; version=0.0.4; charset=utf-8" in response
        assert b'events_total{outcome="ok"} 1\n' in response

        reader, writer = await asyncio.open_connection(server.host, server.port)
        writer.write(b"POST /metrics HTTP/1.1\r\nHost: x\r\n\r\n")
        await writer.drain()
        assert b"HTTP/1.1 405 Method Not Allowed" in await reader.read()
        writer.close()
        await writer.wait_closed()

        reader, writer = await asyncio.open_connection(server.host, server.port)
        writer.write(b"GET /other HTTP/1.1\r\nHost: x\r\n\r\n")
        await writer.drain()
        assert b"HTTP/1.1 404 Not Found" in await reader.read()
        writer.close()
        await writer.wait_closed()

        reader, writer = await asyncio.open_connection(server.host, server.port)
        writer.write(b"BROKEN\r\n\r\n")
        await writer.drain()
        assert b"HTTP/1.1 400 Bad Request" in await reader.read()
        writer.close()
        await writer.wait_closed()

        reader, writer = await asyncio.open_connection(server.host, server.port)
        writer.write(b"GET /metrics HTTP/1.1\r\nX: " + b"a" * 9000 + b"\r\n\r\n")
        await writer.drain()
        assert b"HTTP/1.1 431 Request Header Fields Too Large" in await reader.read()
        writer.close()
        await writer.wait_closed()
    finally:
        await server.close()
        await server.close()
    assert server.is_closed


def test_metrics_server_validation_and_double_start_contract() -> None:
    registry = MetricsRegistry()
    with pytest.raises(ValueError, match="loopback"):
        MetricsServer(registry, host="0.0.0.0")
    with pytest.raises(ValueError, match="port"):
        MetricsServer(registry, port=70000)
    with pytest.raises(ValueError, match="port"):
        MetricsServer(registry, port=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="path"):
        MetricsServer(registry, path="/")
    with pytest.raises(ValueError, match="whitespace"):
        MetricsServer(registry, path="/bad path")
    server = MetricsServer(registry)
    with pytest.raises(RuntimeError, match="not started"):
        _ = server.port
    assert PROCESS_METRICS.get("never-registered") is None
