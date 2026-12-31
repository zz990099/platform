"""Direct and deployment-configured Router client session tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from command_platform_sdk import client_session_config

pytestmark = pytest.mark.unit


def test_client_session_config_builds_direct_client_without_scouting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without ZENOH_CONFIG the SDK keeps the direct local-client defaults."""
    monkeypatch.delenv("ZENOH_CONFIG", raising=False)
    config = client_session_config("tcp/127.0.0.1:17447")

    assert json.loads(config.get_json("mode")) == "client"
    assert json.loads(config.get_json("connect/endpoints")) == ["tcp/127.0.0.1:17447"]
    assert json.loads(config.get_json("scouting/multicast/enabled")) is False
    assert json.loads(config.get_json("scouting/gossip/enabled")) is False


def test_client_session_config_loads_role_config_from_environment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """ZENOH_CONFIG supplies the production mTLS role configuration."""
    role_path = tmp_path / "gateway.json5"
    role_path.write_text(
        json.dumps(
            {
                "mode": "client",
                "connect": {"endpoints": ["tcp/127.0.0.1:17448"]},
                "scouting": {
                    "multicast": {"enabled": False},
                    "gossip": {"enabled": False},
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ZENOH_CONFIG", str(role_path))

    config = client_session_config("tcp/127.0.0.1:17447")

    assert json.loads(config.get_json("connect/endpoints")) == ["tcp/127.0.0.1:17448"]


def test_client_session_config_rejects_blank_endpoint_and_missing_role_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Invalid endpoint and missing role config fail before a Session opens."""
    monkeypatch.delenv("ZENOH_CONFIG", raising=False)
    with pytest.raises(ValueError, match="non-empty"):
        client_session_config(" ")

    missing = tmp_path / "missing.json5"
    monkeypatch.setenv("ZENOH_CONFIG", str(missing))
    with pytest.raises(FileNotFoundError, match="ZENOH_CONFIG"):
        client_session_config("tcp/127.0.0.1:17447")
