"""Public Web Gateway package smoke tests."""

from __future__ import annotations

import pytest

import web_gateway

pytestmark = pytest.mark.unit


def test_web_gateway_package_exports_contract_api() -> None:
    """P6-01: the package exposes its version and documented public helpers."""
    assert web_gateway.__version__ == "0.1.0"
    assert web_gateway.MessageCodec.__module__ == "web_gateway.codec"
    assert web_gateway.GatewayConfig.__module__ == "web_gateway.config"
    assert web_gateway.FramesResponse.__module__ == "web_gateway.models"
    assert set(web_gateway.__all__) >= {
        "MessageCodec",
        "PublishedEvent",
        "GatewayConfig",
        "FramesResponse",
        "TASK_CALL_TIMEOUT_S",
        "TaskControlPlatform",
        "TaskInfoJson",
        "TaskService",
        "TaskTypeCatalog",
        "WebSocketHub",
        "WebSocketLike",
        "task_status_value",
    }
