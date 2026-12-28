"""Resource Manager Node runtime round-trip and validation integration tests."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import pytest
import zenoh

from command_platform.resources.v1 import resource_pb2
from command_platform_contracts.resources.v1.bindings import RESOURCE_SERVICE_BINDINGS
from command_platform_sdk import (
    Node,
    ServiceClient,
    ServiceRejectedError,
    ServiceUnavailableError,
    open_session,
)
from resource_manager import MemoryResourceStore, ResourceManagerConfig, ResourceManagerRuntime
from tests.support.router import RouterEndpoint

pytestmark = pytest.mark.integration

SITE_ID = "site-a"
RESOURCE_ID = "UAV-001"
TASK_ID = "task-1"
CLAIM_P = "11111111-1111-4111-8111-111111111111"
CLAIM_A = "123e4567-e89b-42d3-a456-426614174000"


def _client_config(endpoint: str) -> zenoh.Config:
    config: dict[str, object] = {
        "mode": "client",
        "connect": {"endpoints": [endpoint]},
        "scouting": {
            "multicast": {"enabled": False},
            "gossip": {"enabled": False},
        },
    }
    return zenoh.Config.from_json5(json.dumps(config))


def _claim(
    claim_id: str,
    *,
    site_id: str = SITE_ID,
) -> resource_pb2.Claim:
    return resource_pb2.Claim(
        resource=resource_pb2.ResourceKey(site_id=site_id, resource_id=RESOURCE_ID),
        task_id=TASK_ID,
        claim_id=claim_id,
    )


async def _wait_until(predicate: Callable[[], bool], timeout: float = 3.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met within timeout")
        await asyncio.sleep(0.01)


async def _wait_matching(
    clients: tuple[ServiceClient[Any, Any], ...],
) -> None:
    await _wait_until(lambda: all(client.is_matching for client in clients))


@pytest.mark.asyncio
async def test_runtime_binds_five_services_round_trips_and_rejects_invalid(
    isolated_router: RouterEndpoint,
) -> None:
    """All five endpoints round-trip; invalid branches/sites are rejected without state changes."""
    server_session = await open_session(_client_config(isolated_router.endpoint))
    client_session = await open_session(_client_config(isolated_router.endpoint))
    runtime: ResourceManagerRuntime | None = None
    try:
        config = ResourceManagerConfig(
            site_id=SITE_ID,
            retention_s=60.0,
            router_endpoint=isolated_router.endpoint,
        )
        store = MemoryResourceStore(site_id=SITE_ID, retention_s=60.0)
        runtime = await ResourceManagerRuntime.start(config, session=server_session, store=store)
        assert runtime.config == config
        assert runtime.session is server_session
        assert runtime.node.session is server_session
        assert runtime.store is store
        async with Node("resource-client", client_session) as client_node:
            bindings = RESOURCE_SERVICE_BINDINGS
            acquire = client_node.create_client(bindings.acquire.uid, bindings.acquire.spec)
            release = client_node.create_client(bindings.release.uid, bindings.release.spec)
            withdraw = client_node.create_client(bindings.withdraw.uid, bindings.withdraw.spec)
            get = client_node.create_client(bindings.get.uid, bindings.get.spec)
            get_claim = client_node.create_client(
                bindings.get_claim.uid,
                bindings.get_claim.spec,
            )
            await _wait_matching((acquire, release, withdraw, get, get_claim))

            parent = _claim(CLAIM_P)
            child = _claim(CLAIM_A)
            assert (
                await acquire.call(resource_pb2.AcquireRequest(claim=parent), timeout=2.0)
            ).status == resource_pb2.AcquireResponse.STATUS_GRANTED
            summary = await get.call(
                resource_pb2.GetRequest(resource=parent.resource),
                timeout=2.0,
            )
            assert summary.status == resource_pb2.GetResponse.STATUS_OCCUPIED
            assert summary.owner_task_id == TASK_ID
            assert summary.ref_count == 1
            assert (
                await get_claim.call(resource_pb2.GetRequest(claim=parent), timeout=2.0)
            ).status == resource_pb2.GetResponse.STATUS_GRANTED
            assert (
                await acquire.call(resource_pb2.AcquireRequest(claim=child), timeout=2.0)
            ).status == resource_pb2.AcquireResponse.STATUS_GRANTED
            assert (
                await acquire.call(resource_pb2.AcquireRequest(claim=child), timeout=2.0)
            ).status == resource_pb2.AcquireResponse.STATUS_GRANTED
            assert (
                await withdraw.call(resource_pb2.WithdrawRequest(claim=child), timeout=2.0)
            ).status == resource_pb2.WithdrawResponse.STATUS_CLOSED
            assert (
                await release.call(resource_pb2.ReleaseRequest(claim=parent), timeout=2.0)
            ).status == resource_pb2.ReleaseResponse.STATUS_RELEASED
            assert (
                await get_claim.call(resource_pb2.GetRequest(claim=parent), timeout=2.0)
            ).status == resource_pb2.GetResponse.STATUS_CLOSED
            free = await get.call(
                resource_pb2.GetRequest(resource=parent.resource),
                timeout=2.0,
            )
            assert free.status == resource_pb2.GetResponse.STATUS_FREE

            assert runtime.handler_entries == {
                bindings.acquire.uid: 3,
                bindings.release.uid: 1,
                bindings.withdraw.uid: 1,
                bindings.get.uid: 2,
                bindings.get_claim.uid: 2,
            }
            active_before = store.active_snapshot()
            recent_before = store.recent_snapshot()

            with pytest.raises(ServiceRejectedError):
                await get.call(resource_pb2.GetRequest(claim=parent), timeout=2.0)
            with pytest.raises(ServiceRejectedError):
                await get_claim.call(
                    resource_pb2.GetRequest(resource=parent.resource),
                    timeout=2.0,
                )
            with pytest.raises(ServiceRejectedError):
                await get_claim.call(
                    resource_pb2.GetRequest(claim=_claim(CLAIM_P, site_id="site-b")),
                    timeout=2.0,
                )
            with pytest.raises(ServiceRejectedError):
                await acquire.call(resource_pb2.AcquireRequest(), timeout=2.0)

            assert store.active_snapshot() == active_before
            assert store.recent_snapshot() == recent_before
            assert runtime.handler_entries == {
                bindings.acquire.uid: 4,
                bindings.release.uid: 1,
                bindings.withdraw.uid: 1,
                bindings.get.uid: 3,
                bindings.get_claim.uid: 4,
            }

            await runtime.close()
            await runtime.close()
            assert runtime.is_closed
            assert not server_session.is_closed()  # pyright: ignore[reportUnknownMemberType]
            await _wait_until(lambda: not get.is_matching)
            with pytest.raises(ServiceUnavailableError):
                await get.call(
                    resource_pb2.GetRequest(resource=parent.resource),
                    timeout=1.0,
                )
    finally:
        if runtime is not None:
            await runtime.close()
        client_session.close()  # pyright: ignore[reportUnknownMemberType]
        server_session.close()  # pyright: ignore[reportUnknownMemberType]
