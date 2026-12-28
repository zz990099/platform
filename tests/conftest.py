"""Shared pytest fixtures for isolated infrastructure and deterministic tests."""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.support.processes import ManagedProcess, start_process_endpoint
from tests.support.router import RouterEndpoint, start_isolated_router
from tests.support.synchronization import AsyncGate, ManualClock

ROOT = Path(__file__).resolve().parents[1]
WEB_ROOT = ROOT / "web"


@pytest.fixture
def isolated_router() -> Iterator[RouterEndpoint]:
    """Yield one isolated Router owned by the current test."""
    with start_isolated_router() as endpoint:
        yield endpoint


@pytest.fixture
def isolated_client(isolated_router: RouterEndpoint) -> Iterator[ManagedProcess]:
    """Yield one independent client process connected to the isolated Router."""
    with start_process_endpoint(
        role="client",
        endpoint=isolated_router.endpoint,
    ) as process:
        yield process


@pytest.fixture
def isolated_server(isolated_router: RouterEndpoint) -> Iterator[ManagedProcess]:
    """Yield one independent server process connected to the isolated Router."""
    with start_process_endpoint(
        role="server",
        endpoint=isolated_router.endpoint,
    ) as process:
        yield process


@pytest.fixture
def manual_clock() -> ManualClock:
    """Return a fresh controllable monotonic clock."""
    return ManualClock()


@pytest.fixture
def execution_barrier() -> AsyncGate:
    """Return a fresh explicit async execution barrier."""
    return AsyncGate()


@pytest.fixture(scope="session")
def built_web() -> Path:
    """Build the locked Web workspace once and return the production index."""
    result = subprocess.run(
        ["pnpm", "run", "build"],
        cwd=WEB_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Web production build failed with status {result.returncode}:\n"
            f"{result.stdout}\n{result.stderr}"
        )
    index = WEB_ROOT / "dist" / "index.html"
    if not index.is_file():
        raise RuntimeError(f"Web production build did not create {index}")
    return index
