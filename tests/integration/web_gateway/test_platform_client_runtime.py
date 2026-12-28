"""Real SDK Node integration for the Web Gateway platform client."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import zenoh

from command_platform_contracts.devices.v1.bindings import DEVICE_CATALOG_SERVICE_BINDINGS
from command_platform_contracts.resources.v1.bindings import RESOURCE_SERVICE_BINDINGS
from command_platform_contracts.tasks.v1.bindings import TASK_CONTROL_SERVICE_BINDINGS
from command_platform_sdk import open_session
from tests.support.router import RouterEndpoint
from web_gateway.config import parse_gateway_config
from web_gateway.platform_client import PlatformClient

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[3]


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


@pytest.mark.asyncio
async def test_p602_platform_client_creates_real_sdk_entities_and_closes_node_only(
    isolated_router: RouterEndpoint,
) -> None:
    """P6-02: real Node owns 8 clients and 2 subscriptions without closing external Session."""
    config = parse_gateway_config(
        {
            "site_id": "site-a",
            "router": {"endpoint": isolated_router.endpoint},
            "frames_file": "configs/frames.yaml",
            "device_queries": {
                "max_concurrency": 8,
                "single_timeout_ms": 500,
                "total_timeout_ms": 2000,
            },
            "websocket": {"queue_capacity": 128},
        },
        base_dir=ROOT,
    )
    session = await open_session(_client_config(isolated_router.endpoint))
    try:
        platform = await PlatformClient.start(config, session=session)
        assert platform.client_uids == (
            DEVICE_CATALOG_SERVICE_BINDINGS.list.uid,
            DEVICE_CATALOG_SERVICE_BINDINGS.get.uid,
            RESOURCE_SERVICE_BINDINGS.get.uid,
            TASK_CONTROL_SERVICE_BINDINGS.submit.uid,
            TASK_CONTROL_SERVICE_BINDINGS.get.uid,
            TASK_CONTROL_SERVICE_BINDINGS.list.uid,
            TASK_CONTROL_SERVICE_BINDINGS.cancel.uid,
            TASK_CONTROL_SERVICE_BINDINGS.list_types.uid,
        )
        assert platform.subscription_uids == ("devices/state", "tasks/state")
        assert not platform.is_closed

        await platform.close()
        assert platform.is_closed
        assert not session.is_closed()  # pyright: ignore[reportUnknownMemberType]
        await platform.close()
    finally:
        session.close()  # pyright: ignore[reportUnknownMemberType]
