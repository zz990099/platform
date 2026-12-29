"""Regression coverage for occupied preview ports in the Phase 6 site fixture."""

from __future__ import annotations

import socket
from pathlib import Path

import pytest

from tests.support import phase6_site
from tests.support.phase6_site import start_phase6_site
from tests.support.router import RouterEndpoint

pytestmark = pytest.mark.integration


def test_phase6_site_retries_occupied_preview_port(
    isolated_router: RouterEndpoint,
    tmp_path: Path,
    built_web: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lost port-reservation race must retry with a fresh Vite port."""
    assert built_web.is_file()
    real_reserve = phase6_site.reserve_loopback_port
    gateway_port = real_reserve()
    free_preview_port = real_reserve()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen(1)
        occupied_port = int(occupied.getsockname()[1])
        ports = iter((gateway_port, occupied_port, free_preview_port))
        monkeypatch.setattr(phase6_site, "reserve_loopback_port", lambda: next(ports))

        with start_phase6_site(
            endpoint=isolated_router.endpoint,
            tmp_path=tmp_path,
        ) as site:
            assert site.web_url == f"http://127.0.0.1:{free_preview_port}"
            assert site.get_json("/api/v1/frames")["default_frame"] == "map1"
