"""Integration coverage for isolated client and server process fixtures."""

from __future__ import annotations

import threading

import pytest
import zenoh

from tests.support.processes import ManagedProcess
from tests.support.router import RouterEndpoint

pytestmark = pytest.mark.integration


def _client_config(endpoint: str) -> zenoh.Config:
    """Build a client-only configuration for one isolated Router endpoint."""
    return zenoh.Config.from_json5(
        "{"
        'mode: "client", '
        f'connect: {{ endpoints: ["{endpoint}"] }}, '
        "scouting: { multicast: { enabled: false }, gossip: { enabled: false } }"
        "}"
    )


def _query_payload(session: zenoh.Session, uid: str, timeout_s: float) -> bytes:
    """Query one endpoint and return its single sample payload."""
    received: list[bytes] = []
    completed = threading.Event()

    def on_reply(reply: zenoh.Reply) -> None:
        sample = reply.ok
        if sample is not None:
            received.append(bytes(sample.payload))
            completed.set()

    session.get(uid, on_reply, timeout=timeout_s)
    if not completed.wait(timeout_s):
        raise AssertionError(f"endpoint {uid} did not reply within {timeout_s}s")
    if len(received) != 1:
        raise AssertionError(f"endpoint {uid} returned {len(received)} sample replies")
    return received[0]


def test_isolated_client_and_server_are_real_processes(
    isolated_router: RouterEndpoint,
    isolated_server: ManagedProcess,
    isolated_client: ManagedProcess,
) -> None:
    """Both fixtures run distinct processes that communicate through the Router."""
    assert isolated_server.pid != isolated_client.pid
    assert isolated_server.is_running()
    assert isolated_client.is_running()

    session = zenoh.open(_client_config(isolated_router.endpoint))
    try:
        assert _query_payload(session, isolated_server.uid, 5.0) == (
            f"server:{isolated_server.pid}".encode()
        )
        session.put(  # pyright: ignore[reportUnknownMemberType]
            isolated_client.uid,
            b"client-probe",
        )
        assert isolated_client.wait_for_received(5.0) == b"client-probe"
    finally:
        session.close()  # pyright: ignore[reportUnknownMemberType]

    isolated_server.stop()
    isolated_client.stop()
    assert not isolated_server.is_running()
    assert not isolated_client.is_running()
    assert isolated_server.returncode == 0
    assert isolated_client.returncode == 0
