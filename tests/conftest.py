"""Shared pytest fixtures for isolated infrastructure and deterministic tests."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tests.support.processes import ManagedProcess, start_process_endpoint
from tests.support.router import RouterEndpoint, start_isolated_router
from tests.support.synchronization import AsyncGate, ManualClock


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
