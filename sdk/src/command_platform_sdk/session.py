"""Native Zenoh Session creation for shared SDK Nodes."""

from __future__ import annotations

import zenoh


async def open_session(config: zenoh.Config) -> zenoh.Session:
    """Open one native Session from a running asyncio event loop."""
    return zenoh.open(config)
