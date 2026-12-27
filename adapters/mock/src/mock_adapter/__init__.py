"""In-memory mock device adapter package."""

from mock_adapter.adapter import MockAdapter, MockInstance
from mock_adapter.resources import (
    DISCOVERY_CHANNEL,
    DiscoveryAnnouncement,
    DiscoveryDecodeError,
    MockDeviceSession,
    MockDiscovery,
    MockTransport,
    decode_discovery,
    encode_discovery,
)

__version__ = "0.1.0"

__all__ = [
    "DISCOVERY_CHANNEL",
    "DiscoveryAnnouncement",
    "DiscoveryDecodeError",
    "MockAdapter",
    "MockDeviceSession",
    "MockDiscovery",
    "MockInstance",
    "MockTransport",
    "__version__",
    "decode_discovery",
    "encode_discovery",
]
