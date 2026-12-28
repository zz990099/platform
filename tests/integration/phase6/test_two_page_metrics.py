"""P6-09 single-page and two-page query, concurrency, response, and WS metrics."""

from __future__ import annotations

import json
from pathlib import Path
from typing import cast

import pytest

from tests.support.phase6_site import start_phase6_site
from tests.support.router import RouterEndpoint

pytestmark = pytest.mark.integration


def _mapping(value: object, *, label: str) -> dict[str, object]:
    assert isinstance(value, dict), f"{label} must be a JSON object"
    return cast(dict[str, object], value)


def _require_report(value: dict[str, object] | None, label: str) -> dict[str, object]:
    assert value is not None, f"{label} report was not written"
    return value


@pytest.mark.asyncio
async def test_p609_single_and_two_independent_page_metrics(
    isolated_router: RouterEndpoint,
    tmp_path: Path,
    built_web: Path,
) -> None:
    """Record actual browser queries/concurrency and Gateway bounded queue metrics."""
    assert built_web.is_file()
    e2e_path = tmp_path / "metrics-e2e.json"
    with start_phase6_site(
        endpoint=isolated_router.endpoint,
        tmp_path=tmp_path,
        gateway_metrics=True,
        device_faults=True,
        queue_capacity=128,
    ) as site:
        site.run_browser_spec("e2e-real/metrics.spec.ts", e2e_path)

    e2e = cast(
        dict[str, object],
        json.loads(e2e_path.read_text(encoding="utf-8")),
    )
    assert e2e["scenario"] == "two_page_metrics"
    single = _mapping(e2e["single_page"], label="single_page")
    pair = _mapping(e2e["two_pages"], label="two_pages")
    gateway = _require_report(site.gateway_metrics, "gateway metrics")

    assert cast(int, single["queries"]) >= 4
    assert cast(int, pair["queries"]) >= 8
    assert cast(int, single["concurrency_peak"]) >= 2
    assert cast(int, pair["concurrency_peak"]) >= 2
    assert single["in_flight"] == 0
    assert pair["in_flight"] == 0
    for snapshot in (single, pair):
        timing = _mapping(snapshot["response_time_ms"], label="response_time_ms")
        assert timing["min"] is not None
        assert timing["max"] is not None
        assert timing["avg"] is not None
        assert cast(float, timing["avg"]) >= 0.0
        assert cast(float, timing["max"]) >= cast(float, timing["min"])
        assert cast(int, snapshot["ws_broadcast_events"]) >= 1
        assert cast(int, snapshot["ws_queue_peak"]) >= 1
        assert snapshot["ws_active_after_close"] == 0

    assert single["ws_connections"] == 1
    assert pair["ws_connections"] == 2
    assert pair["independent_pages"] == 2
    assert gateway["queue_capacity"] == 128
    assert gateway["connections_opened"] == 3
    assert gateway["active_connections"] == 0
    assert cast(int, gateway["max_queue_depth"]) >= 1
