"""Native Zenoh Session creation for shared SDK Nodes."""

from __future__ import annotations

import json
import os
from pathlib import Path

import zenoh

_ZENOH_CONFIG_ENV = "ZENOH_CONFIG"


def client_session_config(endpoint: str) -> zenoh.Config:
    """Build a direct Router client config or load a deployment role config."""
    if not endpoint.strip():
        raise ValueError("Router endpoint must be a non-empty string")
    role_config = os.environ.get(_ZENOH_CONFIG_ENV)
    if role_config:
        config_path = Path(role_config)
        if not config_path.is_file():
            raise FileNotFoundError(f"{_ZENOH_CONFIG_ENV} file does not exist: {config_path}")
        return zenoh.Config.from_file(str(config_path))
    return zenoh.Config.from_json5(
        json.dumps(
            {
                "mode": "client",
                "connect": {"endpoints": [endpoint]},
                "scouting": {
                    "multicast": {"enabled": False},
                    "gossip": {"enabled": False},
                },
            },
            sort_keys=True,
        )
    )


async def open_session(config: zenoh.Config) -> zenoh.Session:
    """Open one native Session from a running asyncio event loop."""
    return zenoh.open(config)
