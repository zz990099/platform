"""A8-03 to A8-06 actual-browser acceptance against a running delivered site."""

from __future__ import annotations

import ipaddress
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import cast
from urllib.parse import urlparse

import httpx
import pytest

from tests.support.phase8_browser import compact_report, run_browser_acceptance
from tests.support.phase8_bundle import BundleAcceptanceError

pytestmark = [pytest.mark.integration, pytest.mark.phase8_acceptance]


def _mapping(value: object, *, label: str) -> dict[str, object]:
    if not isinstance(value, Mapping):
        raise AssertionError(f"{label} must be a mapping")
    return dict(cast(Mapping[str, object], value))


def _host_is_loopback(hostname: str) -> bool:
    if hostname == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def _validated_site_url(site_url: str, access_mode: str) -> str:
    parsed = urlparse(site_url)
    if parsed.scheme not in {"http", "https"}:
        raise BundleAcceptanceError("--site-url must use http or https")
    if parsed.hostname is None:
        raise BundleAcceptanceError("--site-url must include an explicit host")
    if parsed.username is not None or parsed.password is not None:
        raise BundleAcceptanceError("--site-url must not contain user credentials")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise BundleAcceptanceError("--site-url must point to the site root without query")
    loopback = _host_is_loopback(parsed.hostname)
    if access_mode == "local" and not loopback:
        raise BundleAcceptanceError("local access requires a loopback --site-url")
    if access_mode == "lan":
        if loopback:
            raise BundleAcceptanceError("lan access requires an explicit non-loopback --site-url")
        try:
            address = ipaddress.ip_address(parsed.hostname)
        except ValueError:
            address = None
        if address is not None and address.is_unspecified:
            raise BundleAcceptanceError("lan access cannot use a wildcard address")
    return f"{parsed.scheme}://{parsed.netloc}"


@pytest.mark.filterwarnings("ignore:record_property is incompatible with junit_family 'xunit2'")
def test_a8_03_to_a8_06_running_site_actual_browser(
    phase8_browser_target: tuple[str, str],
    tmp_path: Path,
    record_property: Callable[[str, object], None],
) -> None:
    """Run the external Playwright flow and retain its sanitized evidence in JUnit."""
    raw_url, access_mode = phase8_browser_target
    site_url = _validated_site_url(raw_url, access_mode)
    response = httpx.get(f"{site_url}/api/v1/devices", timeout=10.0)
    response.raise_for_status()
    devices_payload = _mapping(response.json(), label="devices response")
    raw_devices = devices_payload.get("devices")
    assert isinstance(raw_devices, list)
    assert len(cast(list[object], raw_devices)) == 3

    report = run_browser_acceptance(
        site_url,
        access_mode,
        report_path=tmp_path / "browser-report.json",
        junit_path=tmp_path / "browser-junit.xml",
        timeout_s=300.0,
    )
    assert report.get("scenario") == "delivered_bundle_browser_flow"
    assert report.get("access_mode") == access_mode
    assert report.get("expected_enqueues") == 4
    assert report.get("expected_registered_submissions") == 5
    assert report.get("external_requests") == []
    security = _mapping(report.get("browser_security"), label="browser_security")
    assert security.get("getRandomValues") == "function"
    if access_mode == "local":
        assert security.get("isSecureContext") is True
        assert security.get("randomUuid") == "function"
    elif security.get("protocol") == "http:":
        assert security.get("isSecureContext") is False
        assert security.get("randomUuid") == "undefined"
    tasks = _mapping(report.get("tasks"), label="tasks")
    for name, expected_status in (
        ("success", "SUCCEEDED"),
        ("cancel", "CANCELED"),
        ("reuse", "SUCCEEDED"),
        ("reconnect", "SUCCEEDED"),
    ):
        task = _mapping(tasks.get(name), label=f"tasks.{name}")
        assert task.get("final_status") == expected_status
        assert isinstance(task.get("task_id"), str) and task.get("task_id")
    reconnect = _mapping(report.get("reconnect"), label="reconnect")
    assert reconnect.get("posts_after_reload") == 0
    assert reconnect.get("recovered") is True
    assert cast(int, reconnect.get("blocked_attempts")) >= 1
    record_property("phase8_browser_report_json", compact_report(report))
