"""Direct public-SDK Resource Manager probe for Phase 7 tests."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass

import zenoh

from command_platform.resources.v1 import resource_pb2
from command_platform_contracts.resources.v1.bindings import RESOURCE_SERVICE_BINDINGS
from command_platform_sdk import Node, ServiceClient, open_session
from tests.support.phase6_site import SITE_ID


def _client_config(endpoint: str) -> zenoh.Config:
    return zenoh.Config.from_json5(
        json.dumps(
            {
                "mode": "client",
                "connect": {"endpoints": [endpoint]},
                "scouting": {
                    "multicast": {"enabled": False},
                    "gossip": {"enabled": False},
                },
            }
        )
    )


@dataclass(frozen=True, slots=True)
class ResourceProbeResult:
    summary_status: int
    claim_status: int
    owner_task_id: str | None
    ref_count: int | None


async def _wait_matching(
    summary: ServiceClient[resource_pb2.GetRequest, resource_pb2.GetResponse],
    claim: ServiceClient[resource_pb2.GetRequest, resource_pb2.GetResponse],
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 8.0
    while not (summary.is_matching and claim.is_matching):
        if loop.time() >= deadline:
            raise TimeoutError("Phase 7 resource probe services did not become matchable")
        await asyncio.sleep(0.01)


async def probe_resource_claim(
    *,
    endpoint: str,
    device_id: str,
    task_id: str,
    claim_id: str,
    site_id: str = SITE_ID,
) -> ResourceProbeResult:
    """Read resources/get and resources/get_claim through public SDK clients."""
    session = await open_session(_client_config(endpoint))
    try:
        async with Node("phase7-resource-probe", session) as probe:
            summary_client: ServiceClient[
                resource_pb2.GetRequest,
                resource_pb2.GetResponse,
            ] = probe.create_client(
                RESOURCE_SERVICE_BINDINGS.get.uid,
                RESOURCE_SERVICE_BINDINGS.get.spec,
            )
            claim_client: ServiceClient[
                resource_pb2.GetRequest,
                resource_pb2.GetResponse,
            ] = probe.create_client(
                RESOURCE_SERVICE_BINDINGS.get_claim.uid,
                RESOURCE_SERVICE_BINDINGS.get_claim.spec,
            )
            await _wait_matching(summary_client, claim_client)
            resource = resource_pb2.ResourceKey(
                site_id=site_id,
                resource_id=device_id,
            )
            summary = await summary_client.call(
                resource_pb2.GetRequest(resource=resource),
                timeout=2.0,
            )
            claim = await claim_client.call(
                resource_pb2.GetRequest(
                    claim=resource_pb2.Claim(
                        resource=resource,
                        task_id=task_id,
                        claim_id=claim_id,
                    )
                ),
                timeout=2.0,
            )
            return ResourceProbeResult(
                summary_status=int(summary.status),
                claim_status=int(claim.status),
                owner_task_id=(
                    summary.owner_task_id if summary.HasField("owner_task_id") else None
                ),
                ref_count=summary.ref_count if summary.HasField("ref_count") else None,
            )
    finally:
        session.close()  # pyright: ignore[reportUnknownMemberType]


async def probe_resource_summary(
    *,
    endpoint: str,
    device_id: str,
    site_id: str = SITE_ID,
) -> ResourceProbeResult:
    """Read only the read-authorized resource summary through the public SDK."""
    session = await open_session(_client_config(endpoint))
    try:
        async with Node("phase8-resource-probe", session) as probe:
            summary_client: ServiceClient[
                resource_pb2.GetRequest,
                resource_pb2.GetResponse,
            ] = probe.create_client(
                RESOURCE_SERVICE_BINDINGS.get.uid,
                RESOURCE_SERVICE_BINDINGS.get.spec,
            )
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 8.0
            while not bool(summary_client.is_matching):
                if loop.time() >= deadline:
                    raise TimeoutError("resource summary service did not become matchable")
                await asyncio.sleep(0.01)
            summary = await summary_client.call(
                resource_pb2.GetRequest(
                    resource=resource_pb2.ResourceKey(
                        site_id=site_id,
                        resource_id=device_id,
                    )
                ),
                timeout=2.0,
            )
            return ResourceProbeResult(
                summary_status=int(summary.status),
                claim_status=0,
                owner_task_id=(
                    summary.owner_task_id if summary.HasField("owner_task_id") else None
                ),
                ref_count=summary.ref_count if summary.HasField("ref_count") else None,
            )
    finally:
        session.close()  # pyright: ignore[reportUnknownMemberType]
