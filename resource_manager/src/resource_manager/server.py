"""Node-backed Resource Manager runtime exposing the five Resource Service endpoints."""

from __future__ import annotations

from types import TracebackType
from typing import Self

import zenoh

from command_platform.resources.v1 import resource_pb2
from command_platform_contracts.resources.v1.bindings import (
    RESOURCE_SERVICE_BINDINGS,
    validate_acquire_request,
    validate_get_claim_request,
    validate_get_resource_request,
    validate_release_request,
    validate_withdraw_request,
)
from command_platform_runtime import PROCESS_METRICS
from command_platform_sdk import Node
from resource_manager.config import ResourceManagerConfig
from resource_manager.store import MemoryResourceStore


class ResourceManagerRuntime:
    """Own one Node with the five resource services and a memory store."""

    def __init__(
        self,
        *,
        config: ResourceManagerConfig,
        session: zenoh.Session,
        node: Node,
        store: MemoryResourceStore,
        handler_entries: dict[str, int],
    ) -> None:
        self._config = config
        self._session = session
        self._node = node
        self._store = store
        self._handler_entries = handler_entries
        self._closed = False

    @classmethod
    async def start(
        cls,
        config: ResourceManagerConfig,
        *,
        session: zenoh.Session,
        store: MemoryResourceStore | None = None,
    ) -> Self:
        """Create the Node, bind five services, and roll back on registration failure."""
        active_store = (
            store
            if store is not None
            else MemoryResourceStore(
                site_id=config.site_id,
                retention_s=config.retention_s,
                metrics=PROCESS_METRICS,
            )
        )
        node = Node("resource-manager", session)
        bindings = RESOURCE_SERVICE_BINDINGS
        entries = {
            bindings.acquire.uid: 0,
            bindings.release.uid: 0,
            bindings.withdraw.uid: 0,
            bindings.get.uid: 0,
            bindings.get_claim.uid: 0,
        }
        try:

            async def acquire(
                request: resource_pb2.AcquireRequest,
            ) -> resource_pb2.AcquireResponse:
                entries[bindings.acquire.uid] += 1
                claim = validate_acquire_request(
                    request,
                    expected_site_id=config.site_id,
                )
                return active_store.acquire(claim)

            async def release(
                request: resource_pb2.ReleaseRequest,
            ) -> resource_pb2.ReleaseResponse:
                entries[bindings.release.uid] += 1
                claim = validate_release_request(
                    request,
                    expected_site_id=config.site_id,
                )
                return active_store.release(claim)

            async def withdraw(
                request: resource_pb2.WithdrawRequest,
            ) -> resource_pb2.WithdrawResponse:
                entries[bindings.withdraw.uid] += 1
                claim = validate_withdraw_request(
                    request,
                    expected_site_id=config.site_id,
                )
                return active_store.withdraw(claim)

            async def get(request: resource_pb2.GetRequest) -> resource_pb2.GetResponse:
                entries[bindings.get.uid] += 1
                resource = validate_get_resource_request(
                    request,
                    expected_site_id=config.site_id,
                )
                return active_store.get(resource)

            async def get_claim(request: resource_pb2.GetRequest) -> resource_pb2.GetResponse:
                entries[bindings.get_claim.uid] += 1
                claim = validate_get_claim_request(
                    request,
                    expected_site_id=config.site_id,
                )
                return active_store.get_claim(claim)

            node.create_service(bindings.acquire.uid, bindings.acquire.spec, acquire)
            node.create_service(bindings.release.uid, bindings.release.spec, release)
            node.create_service(bindings.withdraw.uid, bindings.withdraw.spec, withdraw)
            node.create_service(bindings.get.uid, bindings.get.spec, get)
            node.create_service(bindings.get_claim.uid, bindings.get_claim.spec, get_claim)
        except Exception:
            await node.close()
            raise

        return cls(
            config=config,
            session=session,
            node=node,
            store=active_store,
            handler_entries=entries,
        )

    @property
    def config(self) -> ResourceManagerConfig:
        """Return the validated startup configuration."""
        return self._config

    @property
    def session(self) -> zenoh.Session:
        """Return the caller-owned Session used by this runtime."""
        return self._session

    @property
    def node(self) -> Node:
        """Return the owned SDK Node."""
        return self._node

    @property
    def store(self) -> MemoryResourceStore:
        """Return the synchronous memory store shared by all five handlers."""
        return self._store

    @property
    def handler_entries(self) -> dict[str, int]:
        """Return a copy of per-UID handler entry counters."""
        return dict(self._handler_entries)

    @property
    def is_closed(self) -> bool:
        """Return whether Node cleanup has started."""
        return self._closed

    async def close(self) -> None:
        """Stop accepting requests and close the owned Node exactly once."""
        if self._closed:
            return
        self._closed = True
        await self._node.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        await self.close()


__all__ = ["ResourceManagerRuntime"]
