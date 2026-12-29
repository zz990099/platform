"""CLI options and fixtures for delivered-bundle Phase 8 acceptance."""

from __future__ import annotations

from pathlib import Path

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("phase8", "Phase 8 delivered-bundle acceptance")
    group.addoption(
        "--bundle-dir",
        action="store",
        default=None,
        help="Existing offline bundle directory for bundle and isolated-site checks",
    )
    group.addoption(
        "--site-url",
        action="store",
        default=None,
        help="Running delivered-site HTTP URL for external browser acceptance",
    )
    group.addoption(
        "--access-mode",
        action="store",
        choices=("local", "lan"),
        default=None,
        help="Expected browser access mode for --site-url",
    )


@pytest.fixture
def phase8_bundle_dir(request: pytest.FixtureRequest) -> Path:
    """Return the explicit bundle directory, or skip when the suite is not invoked."""
    raw = request.config.getoption("--bundle-dir")
    if raw is None:
        pytest.skip("--bundle-dir is required to run delivered-bundle acceptance")
    path = Path(raw).expanduser().resolve()
    if not path.is_dir():
        pytest.fail(f"--bundle-dir is not a directory: {path}")
    return path


@pytest.fixture
def phase8_browser_target(request: pytest.FixtureRequest) -> tuple[str, str]:
    """Return the explicit running-site URL and access mode."""
    site_url = request.config.getoption("--site-url")
    access_mode = request.config.getoption("--access-mode")
    if site_url is None and access_mode is None:
        pytest.skip("--site-url and --access-mode are required for browser acceptance")
    if not isinstance(site_url, str) or not site_url:
        pytest.fail("--site-url is required with --access-mode")
    if not isinstance(access_mode, str) or access_mode not in {"local", "lan"}:
        pytest.fail("--access-mode must be local or lan")
    return site_url, access_mode
