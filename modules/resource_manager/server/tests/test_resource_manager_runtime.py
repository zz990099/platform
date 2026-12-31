"""Resource Manager runtime binding and validation tests."""

from __future__ import annotations

from typing import Any, ClassVar, cast

import pytest

import resource_manager.server as server_module
from resource_manager import ResourceManagerConfig, ResourceManagerRuntime

SITE_ID = "site-a"


class _FailingNode:
    """Fake Node that fails on the third service registration and records cleanup."""

    instances: ClassVar[list[_FailingNode]] = []
    fail_on: ClassVar[int | None] = 2

    def __init__(self, name: str, session: object) -> None:
        self.name = name
        self.session = session
        self.services: list[str] = []
        self.closed = False
        self.instances.append(self)

    def create_service(self, uid: str, spec: object, handler: object) -> None:
        del spec, handler
        if self.fail_on is not None and len(self.services) == self.fail_on:
            raise RuntimeError("registration failed")
        self.services.append(uid)

    async def close(self) -> None:
        self.closed = True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_runtime_start_rolls_back_node_when_service_registration_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A registration failure closes the partially populated Node and re-raises."""
    _FailingNode.instances.clear()
    _FailingNode.fail_on = 2
    monkeypatch.setattr(server_module, "Node", _FailingNode)
    config = ResourceManagerConfig(
        site_id=SITE_ID,
        retention_s=10.0,
        router_endpoint="tcp/127.0.0.1:7447",
    )
    with pytest.raises(RuntimeError, match="registration failed"):
        await ResourceManagerRuntime.start(config, session=cast(Any, object()))
    assert len(_FailingNode.instances) == 1
    assert len(_FailingNode.instances[0].services) == 2
    assert _FailingNode.instances[0].closed


@pytest.mark.unit
@pytest.mark.asyncio
async def test_runtime_async_context_manager_closes_node(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Entering and leaving the runtime context closes the owned Node."""
    _FailingNode.instances.clear()
    _FailingNode.fail_on = None
    monkeypatch.setattr(server_module, "Node", _FailingNode)
    config = ResourceManagerConfig(
        site_id=SITE_ID,
        retention_s=10.0,
        router_endpoint="tcp/127.0.0.1:7447",
    )
    runtime = await ResourceManagerRuntime.start(config, session=cast(Any, object()))
    assert len(_FailingNode.instances) == 1
    assert len(_FailingNode.instances[0].services) == 5
    async with runtime as entered:
        assert entered is runtime
        assert not _FailingNode.instances[0].closed
    assert _FailingNode.instances[0].closed
    assert runtime.is_closed
