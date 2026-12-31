"""Package-local checks for the in-memory mock adapter."""

from __future__ import annotations

import pytest

import mock_adapter

pytestmark = pytest.mark.unit


def test_mock_adapter_exports_version() -> None:
    """The package exposes its locked version and mock runtime API."""
    assert mock_adapter.__version__ == "0.1.0"
    assert set(mock_adapter.__all__) == {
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
    }
