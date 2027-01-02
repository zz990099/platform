"""Z4/A3-02 real mTLS role, split-entry, and branch-validation acceptance tests."""

from __future__ import annotations

import asyncio
import tempfile
from collections.abc import Callable
from contextlib import AsyncExitStack, suppress
from pathlib import Path
from typing import cast
from uuid import UUID

import pytest
import zenoh

from command_platform.resources.v1 import resource_pb2
from command_platform.resources.v1.bindings import RESOURCE_SERVICE_BINDINGS
from command_platform_sdk import (
    Node,
    ServiceClient,
    ServiceRejectedError,
    open_session,
)
from resource_manager import (
    ActiveSnapshot,
    MemoryResourceStore,
    RecentSnapshot,
    ResourceManagerConfig,
    ResourceManagerRuntime,
)
from tests.support.router import RouterEndpoint, start_isolated_router_with_config
from tests.support.tls_router import (
    CONTAINER_CERT_DIR,
    TlsMaterial,
    generate_tls_material,
    render_tls_router_config,
)

pytestmark = pytest.mark.integration

SITE_ID = "site-a"
ROLES = ("gateway", "device-manager", "orchestrator", "resource-manager", "other")


def _resource_access_control() -> dict[str, object]:
    """Allow exact client write UIDs, gateway summary, and deny others by default."""
    bindings = RESOURCE_SERVICE_BINDINGS
    summary_uid = bindings.get.uid
    all_uids = (
        bindings.acquire.uid,
        bindings.release.uid,
        bindings.withdraw.uid,
        bindings.get.uid,
        bindings.get_claim.uid,
    )
    orchestrator_uids = (
        bindings.acquire.uid,
        bindings.release.uid,
        bindings.withdraw.uid,
        bindings.get_claim.uid,
    )
    rules: list[dict[str, object]] = []
    policy_rules: dict[str, list[str]] = {role: [] for role in ROLES}

    def allow(
        rule_id: str,
        subjects: tuple[str, ...],
        flows: tuple[str, ...],
        messages: tuple[str, ...],
        key_exprs: tuple[str, ...],
    ) -> None:
        rules.append(
            {
                "id": rule_id,
                "permission": "allow",
                "flows": list(flows),
                "messages": list(messages),
                "key_exprs": list(key_exprs),
            }
        )
        for subject in subjects:
            policy_rules[subject].append(rule_id)

    allow(
        "resource_manager_declare_queryable_in",
        ("resource-manager",),
        ("ingress",),
        ("declare_queryable",),
        all_uids,
    )
    allow(
        "resource_manager_query_out",
        ("resource-manager",),
        ("egress",),
        ("query",),
        all_uids,
    )
    allow(
        "resource_manager_reply_in",
        ("resource-manager",),
        ("ingress",),
        ("reply",),
        all_uids,
    )
    allow(
        "device_manager_query_in",
        ("device-manager",),
        ("ingress",),
        ("query",),
        all_uids,
    )
    allow(
        "device_manager_declare_queryable_out",
        ("device-manager",),
        ("egress",),
        ("declare_queryable",),
        all_uids,
    )
    allow(
        "device_manager_reply_out",
        ("device-manager",),
        ("egress",),
        ("reply",),
        all_uids,
    )
    allow(
        "orchestrator_query_in",
        ("orchestrator",),
        ("ingress",),
        ("query",),
        orchestrator_uids,
    )
    allow(
        "orchestrator_declare_queryable_out",
        ("orchestrator",),
        ("egress",),
        ("declare_queryable",),
        orchestrator_uids,
    )
    allow(
        "orchestrator_reply_out",
        ("orchestrator",),
        ("egress",),
        ("reply",),
        orchestrator_uids,
    )
    allow(
        "gateway_summary_query_in",
        ("gateway",),
        ("ingress",),
        ("query",),
        (summary_uid,),
    )
    allow(
        "gateway_summary_declare_queryable_out",
        ("gateway",),
        ("egress",),
        ("declare_queryable",),
        (summary_uid,),
    )
    allow(
        "gateway_summary_reply_out",
        ("gateway",),
        ("egress",),
        ("reply",),
        (summary_uid,),
    )
    return {
        "enabled": True,
        "default_permission": "deny",
        "rules": rules,
        "subjects": [{"id": role, "cert_common_names": [role]} for role in ROLES],
        "policies": [
            {
                "id": f"policy_{role}",
                "subjects": [role],
                "rules": policy_rules[role],
            }
            for role in ROLES
            if policy_rules[role]
        ],
    }


def _render_config(
    *,
    listen_endpoint: str,
    ca_certificate: str,
    server_certificate: str,
    server_private_key: str,
) -> str:
    return render_tls_router_config(
        listen_endpoint=listen_endpoint,
        ca_certificate=ca_certificate,
        server_certificate=server_certificate,
        server_private_key=server_private_key,
        access_control=_resource_access_control(),
    )


def _claim_id(round_index: int, slot: int) -> str:
    return str(UUID(int=(round_index + 1) * 100 + slot))


def _claim(
    *,
    resource_id: str,
    task_id: str,
    claim_id: str,
    site_id: str = SITE_ID,
) -> resource_pb2.Claim:
    return resource_pb2.Claim(
        resource=resource_pb2.ResourceKey(site_id=site_id, resource_id=resource_id),
        task_id=task_id,
        claim_id=claim_id,
    )


async def _wait_until(predicate: Callable[[], bool], timeout: float = 3.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met within timeout")
        await asyncio.sleep(0.01)


async def _open_role_node(
    stack: AsyncExitStack,
    material: TlsMaterial,
    endpoint: str,
    role: str,
) -> Node:
    session = await open_session(material.client_config(endpoint, role))

    def close_session() -> None:
        session.close()  # pyright: ignore[reportUnknownMemberType]

    stack.callback(close_session)
    return await stack.enter_async_context(Node(f"acl-{role}", session))


async def _raw_service_query(
    session: zenoh.Session,
    *,
    uid: str,
    contract: str,
    payload: bytes,
    timeout: float = 0.3,
) -> list[bytes]:
    """Issue one raw Service query and return all visible reply payloads."""
    querier = session.declare_querier(
        uid,
        target=zenoh.QueryTarget.ALL,
        consolidation=zenoh.ConsolidationMode.NONE,
        timeout=timeout,
    )
    try:
        handler = querier.get(
            handler=zenoh.handlers.FifoChannel(8),
            payload=payload,
            attachment=b"command-platform.service.v1:" + contract.encode("utf-8"),
            cancellation_token=zenoh.CancellationToken(),  # pyright: ignore[reportArgumentType]
        )

        def read_replies() -> list[bytes]:
            replies: list[bytes] = []
            while True:
                try:
                    reply = handler.recv()
                except zenoh.ZError:
                    return replies
                sample = reply.ok
                if sample is not None:
                    replies.append(bytes(sample.payload))

        return await asyncio.to_thread(read_replies)
    except zenoh.ZError:
        return []
    finally:
        with suppress(zenoh.ZError):
            querier.undeclare()  # pyright: ignore[reportUnknownMemberType]


def _snapshot(
    store: MemoryResourceStore,
) -> tuple[frozenset[ActiveSnapshot], frozenset[RecentSnapshot]]:
    return store.active_snapshot(), store.recent_snapshot()


@pytest.mark.asyncio
async def test_a302_mtls_split_entries_and_role_boundaries() -> None:
    """A3-02/Z4: three rounds of 11 split-entry assertions, writes, and cleanup."""
    with tempfile.TemporaryDirectory(prefix="cp-resource-acl-") as material_dir:
        material = generate_tls_material(Path(material_dir), client_roles=ROLES)

        def render_native(port: int) -> str:
            return _render_config(
                listen_endpoint=f"tls/127.0.0.1:{port}",
                ca_certificate=str(material.ca_certificate),
                server_certificate=str(material.server_certificate),
                server_private_key=str(material.server_private_key),
            )

        def render_compose() -> str:
            return _render_config(
                listen_endpoint="tls/0.0.0.0:7447",
                ca_certificate=f"{CONTAINER_CERT_DIR}/ca.pem",
                server_certificate=f"{CONTAINER_CERT_DIR}/server.pem",
                server_private_key=f"{CONTAINER_CERT_DIR}/server.key",
            )

        with start_isolated_router_with_config(
            render_native=render_native,
            render_compose=render_compose,
            client_endpoint=lambda port: f"tls/localhost:{port}",
            compose_volumes=((material.root, CONTAINER_CERT_DIR),),
        ) as router:
            await _run_acl_rounds(router, material)


async def _run_acl_rounds(router: RouterEndpoint, material: TlsMaterial) -> None:
    bindings = RESOURCE_SERVICE_BINDINGS
    store = MemoryResourceStore(site_id=SITE_ID, retention_s=30.0)
    rm_session = await open_session(material.client_config(router.endpoint, "resource-manager"))
    config = ResourceManagerConfig(
        site_id=SITE_ID,
        retention_s=30.0,
        router_endpoint=router.endpoint,
    )

    async with AsyncExitStack() as stack:

        def close_rm_session() -> None:
            rm_session.close()  # pyright: ignore[reportUnknownMemberType]

        stack.callback(close_rm_session)
        runtime = await ResourceManagerRuntime.start(config, session=rm_session, store=store)
        stack.push_async_callback(runtime.close)
        gateway_node = await _open_role_node(stack, material, router.endpoint, "gateway")
        dm_node = await _open_role_node(stack, material, router.endpoint, "device-manager")
        orchestrator_node = await _open_role_node(
            stack,
            material,
            router.endpoint,
            "orchestrator",
        )
        other_node = await _open_role_node(stack, material, router.endpoint, "other")

        gateway_summary: ServiceClient[resource_pb2.GetRequest, resource_pb2.GetResponse] = (
            gateway_node.create_client(bindings.get.uid, bindings.get.spec)
        )
        dm_acquire: ServiceClient[resource_pb2.AcquireRequest, resource_pb2.AcquireResponse] = (
            dm_node.create_client(bindings.acquire.uid, bindings.acquire.spec)
        )
        dm_release: ServiceClient[resource_pb2.ReleaseRequest, resource_pb2.ReleaseResponse] = (
            dm_node.create_client(bindings.release.uid, bindings.release.spec)
        )
        dm_withdraw: ServiceClient[resource_pb2.WithdrawRequest, resource_pb2.WithdrawResponse] = (
            dm_node.create_client(bindings.withdraw.uid, bindings.withdraw.spec)
        )
        dm_summary: ServiceClient[resource_pb2.GetRequest, resource_pb2.GetResponse] = (
            dm_node.create_client(bindings.get.uid, bindings.get.spec)
        )
        dm_claim: ServiceClient[resource_pb2.GetRequest, resource_pb2.GetResponse] = (
            dm_node.create_client(bindings.get_claim.uid, bindings.get_claim.spec)
        )
        orchestrator_acquire: ServiceClient[
            resource_pb2.AcquireRequest,
            resource_pb2.AcquireResponse,
        ] = orchestrator_node.create_client(bindings.acquire.uid, bindings.acquire.spec)
        orchestrator_release: ServiceClient[
            resource_pb2.ReleaseRequest,
            resource_pb2.ReleaseResponse,
        ] = orchestrator_node.create_client(bindings.release.uid, bindings.release.spec)
        orchestrator_withdraw: ServiceClient[
            resource_pb2.WithdrawRequest,
            resource_pb2.WithdrawResponse,
        ] = orchestrator_node.create_client(bindings.withdraw.uid, bindings.withdraw.spec)
        orchestrator_claim: ServiceClient[
            resource_pb2.GetRequest,
            resource_pb2.GetResponse,
        ] = orchestrator_node.create_client(bindings.get_claim.uid, bindings.get_claim.spec)
        await _wait_until(
            lambda: (
                gateway_summary.is_matching
                and dm_acquire.is_matching
                and dm_release.is_matching
                and dm_withdraw.is_matching
                and dm_summary.is_matching
                and dm_claim.is_matching
                and orchestrator_acquire.is_matching
                and orchestrator_release.is_matching
                and orchestrator_withdraw.is_matching
                and orchestrator_claim.is_matching
            )
        )

        for round_index in range(3):
            resource_id = f"UAV-ACL-{round_index}"
            task_id = f"task-t1-{round_index}"
            parent = _claim(
                resource_id=resource_id,
                task_id=task_id,
                claim_id=_claim_id(round_index, 1),
            )
            child = _claim(
                resource_id=resource_id,
                task_id=task_id,
                claim_id=_claim_id(round_index, 2),
            )
            withdrawn = _claim(
                resource_id=resource_id,
                task_id=task_id,
                claim_id=_claim_id(round_index, 3),
            )
            entries_before_round = runtime.handler_entries

            # 1. Legal write and summary/detail control before the split-entry probes.
            assert (
                await dm_acquire.call(
                    resource_pb2.AcquireRequest(claim=parent),
                    timeout=2.0,
                )
            ).status == resource_pb2.AcquireResponse.STATUS_GRANTED
            summary = await gateway_summary.call(
                resource_pb2.GetRequest(resource=parent.resource),
                timeout=2.0,
            )
            assert summary.status == resource_pb2.GetResponse.STATUS_OCCUPIED
            assert summary.owner_task_id == task_id
            assert summary.ref_count == 1
            assert (
                await dm_claim.call(
                    resource_pb2.GetRequest(claim=parent),
                    timeout=2.0,
                )
            ).status == resource_pb2.GetResponse.STATUS_GRANTED
            active_before_probes = store.active_snapshot()
            recent_before_probes = store.recent_snapshot()

            # 2. Gateway sends a claim branch to resources/get: handler rejects it.
            entries_before = runtime.handler_entries
            with pytest.raises(ServiceRejectedError) as rejected:
                await gateway_summary.call(
                    resource_pb2.GetRequest(claim=parent),
                    timeout=2.0,
                )
            assert rejected.value.reason == "HANDLER_ERROR"
            assert runtime.handler_entries[bindings.get.uid] == entries_before[bindings.get.uid] + 1
            assert _snapshot(store) == (
                active_before_probes,
                recent_before_probes,
            )

            # 3. Gateway cannot reach resources/get_claim or any write UID.
            entries_before_denied = runtime.handler_entries
            gateway_session = gateway_node.session
            denied_queries = (
                (
                    bindings.get_claim.uid,
                    bindings.get_claim.spec.contract,
                    resource_pb2.GetRequest(claim=parent).SerializeToString(),
                ),
                (
                    bindings.acquire.uid,
                    bindings.acquire.spec.contract,
                    resource_pb2.AcquireRequest(claim=child).SerializeToString(),
                ),
                (
                    bindings.release.uid,
                    bindings.release.spec.contract,
                    resource_pb2.ReleaseRequest(claim=parent).SerializeToString(),
                ),
                (
                    bindings.withdraw.uid,
                    bindings.withdraw.spec.contract,
                    resource_pb2.WithdrawRequest(claim=withdrawn).SerializeToString(),
                ),
            )
            for uid, contract, payload in denied_queries:
                assert (
                    await _raw_service_query(
                        gateway_session,
                        uid=uid,
                        contract=contract,
                        payload=payload,
                    )
                    == []
                )
            assert runtime.handler_entries == entries_before_denied
            assert _snapshot(store) == (
                active_before_probes,
                recent_before_probes,
            )

            # 4. Device Manager branch swaps and cross-site claims are rejected.
            entries_before_swaps = runtime.handler_entries
            with pytest.raises(ServiceRejectedError):
                await dm_claim.call(
                    resource_pb2.GetRequest(resource=parent.resource),
                    timeout=2.0,
                )
            with pytest.raises(ServiceRejectedError):
                await dm_summary.call(
                    resource_pb2.GetRequest(claim=parent),
                    timeout=2.0,
                )
            with pytest.raises(ServiceRejectedError):
                await dm_claim.call(
                    resource_pb2.GetRequest(
                        claim=_claim(
                            resource_id=resource_id,
                            task_id=task_id,
                            claim_id=parent.claim_id,
                            site_id="site-b",
                        )
                    ),
                    timeout=2.0,
                )
            assert runtime.handler_entries[bindings.get_claim.uid] == (
                entries_before_swaps[bindings.get_claim.uid] + 2
            )
            assert runtime.handler_entries[bindings.get.uid] == (
                entries_before_swaps[bindings.get.uid] + 1
            )
            assert _snapshot(store) == (
                active_before_probes,
                recent_before_probes,
            )

            # 5. Device Manager performs three writes and observes cleanup.
            assert (
                await dm_acquire.call(
                    resource_pb2.AcquireRequest(claim=child),
                    timeout=2.0,
                )
            ).status == resource_pb2.AcquireResponse.STATUS_GRANTED
            assert (
                await dm_release.call(
                    resource_pb2.ReleaseRequest(claim=child),
                    timeout=2.0,
                )
            ).status == resource_pb2.ReleaseResponse.STATUS_RELEASED
            assert (
                await dm_withdraw.call(
                    resource_pb2.WithdrawRequest(claim=withdrawn),
                    timeout=2.0,
                )
            ).status == resource_pb2.WithdrawResponse.STATUS_CLOSED
            assert (
                await dm_claim.call(
                    resource_pb2.GetRequest(claim=child),
                    timeout=2.0,
                )
            ).status == resource_pb2.GetResponse.STATUS_CLOSED
            assert (
                await dm_claim.call(
                    resource_pb2.GetRequest(claim=withdrawn),
                    timeout=2.0,
                )
            ).status == resource_pb2.GetResponse.STATUS_CLOSED
            occupied = await dm_summary.call(
                resource_pb2.GetRequest(resource=parent.resource),
                timeout=2.0,
            )
            assert occupied.owner_task_id == task_id
            assert occupied.ref_count == 1

            # 6. Legal control after the probes and final parent release.
            after = await gateway_summary.call(
                resource_pb2.GetRequest(resource=parent.resource),
                timeout=2.0,
            )
            assert after.status == resource_pb2.GetResponse.STATUS_OCCUPIED
            assert after.ref_count == 1
            assert (
                await dm_claim.call(
                    resource_pb2.GetRequest(claim=parent),
                    timeout=2.0,
                )
            ).status == resource_pb2.GetResponse.STATUS_GRANTED
            assert (
                await dm_release.call(
                    resource_pb2.ReleaseRequest(claim=parent),
                    timeout=2.0,
                )
            ).status == resource_pb2.ReleaseResponse.STATUS_RELEASED
            assert store.active_snapshot() == frozenset()

            entries_after = runtime.handler_entries
            assert entries_after[bindings.acquire.uid] == (
                entries_before_round[bindings.acquire.uid] + 2
            )
            assert entries_after[bindings.release.uid] == (
                entries_before_round[bindings.release.uid] + 2
            )
            assert entries_after[bindings.withdraw.uid] == (
                entries_before_round[bindings.withdraw.uid] + 1
            )
            assert entries_after[bindings.get.uid] == (entries_before_round[bindings.get.uid] + 5)
            assert entries_after[bindings.get_claim.uid] == (
                entries_before_round[bindings.get_claim.uid] + 6
            )

        # Orchestrator role has exact write/claim UIDs but no summary permission.
        orchestrator_entries_before = runtime.handler_entries
        released = _claim(
            resource_id="UAV-ORCH-RELEASED",
            task_id="task-orchestrator",
            claim_id=_claim_id(9, 1),
        )
        withdrawn = _claim(
            resource_id="UAV-ORCH-WITHDRAWN",
            task_id="task-orchestrator",
            claim_id=_claim_id(9, 2),
        )
        assert (
            await orchestrator_acquire.call(
                resource_pb2.AcquireRequest(claim=released),
                timeout=2.0,
            )
        ).status == resource_pb2.AcquireResponse.STATUS_GRANTED
        assert (
            await orchestrator_claim.call(
                resource_pb2.GetRequest(claim=released),
                timeout=2.0,
            )
        ).status == resource_pb2.GetResponse.STATUS_GRANTED
        assert (
            await orchestrator_release.call(
                resource_pb2.ReleaseRequest(claim=released),
                timeout=2.0,
            )
        ).status == resource_pb2.ReleaseResponse.STATUS_RELEASED
        assert (
            await orchestrator_claim.call(
                resource_pb2.GetRequest(claim=released),
                timeout=2.0,
            )
        ).status == resource_pb2.GetResponse.STATUS_CLOSED
        assert (
            await orchestrator_acquire.call(
                resource_pb2.AcquireRequest(claim=withdrawn),
                timeout=2.0,
            )
        ).status == resource_pb2.AcquireResponse.STATUS_GRANTED
        assert (
            await orchestrator_withdraw.call(
                resource_pb2.WithdrawRequest(claim=withdrawn),
                timeout=2.0,
            )
        ).status == resource_pb2.WithdrawResponse.STATUS_CLOSED
        assert (
            await orchestrator_claim.call(
                resource_pb2.GetRequest(claim=withdrawn),
                timeout=2.0,
            )
        ).status == resource_pb2.GetResponse.STATUS_CLOSED
        orchestrator_entries_after = runtime.handler_entries
        assert orchestrator_entries_after[bindings.acquire.uid] == (
            orchestrator_entries_before[bindings.acquire.uid] + 2
        )
        assert orchestrator_entries_after[bindings.release.uid] == (
            orchestrator_entries_before[bindings.release.uid] + 1
        )
        assert orchestrator_entries_after[bindings.withdraw.uid] == (
            orchestrator_entries_before[bindings.withdraw.uid] + 1
        )
        assert orchestrator_entries_after[bindings.get_claim.uid] == (
            orchestrator_entries_before[bindings.get_claim.uid] + 3
        )
        assert store.active_snapshot() == frozenset()

        # Orchestrator is not allowed to query the summary UID.
        entries_before_orchestrator_summary = runtime.handler_entries
        assert (
            await _raw_service_query(
                orchestrator_node.session,
                uid=bindings.get.uid,
                contract=bindings.get.spec.contract,
                payload=resource_pb2.GetRequest(
                    resource=resource_pb2.ResourceKey(
                        site_id=SITE_ID,
                        resource_id="UAV-ORCH-RELEASED",
                    )
                ).SerializeToString(),
            )
            == []
        )
        assert runtime.handler_entries == entries_before_orchestrator_summary

        # Receiving RM declarations does not let the orchestrator serve the same UID.
        def impersonating_reply(query: zenoh.Query) -> None:
            with suppress(zenoh.ZError):
                query.reply(query.key_expr, b"orchestrator:fake")  # pyright: ignore[reportUnknownMemberType]
                query.drop()  # pyright: ignore[reportUnknownMemberType]

        fake_queryable: zenoh.Queryable[object] | None = None
        try:
            try:
                fake_queryable = cast(
                    zenoh.Queryable[object],
                    orchestrator_node.session.declare_queryable(
                        bindings.acquire.uid,
                        zenoh.handlers.Callback(impersonating_reply, indirect=False),
                        complete=True,
                    ),
                )
            except zenoh.ZError:
                fake_queryable = None
            if fake_queryable is not None:
                replies = await _raw_service_query(
                    dm_node.session,
                    uid=bindings.acquire.uid,
                    contract=bindings.acquire.spec.contract,
                    payload=b"\xff",
                    timeout=0.5,
                )
                assert b"orchestrator:fake" not in replies
        finally:
            if fake_queryable is not None:
                with suppress(zenoh.ZError):
                    fake_queryable.undeclare()  # pyright: ignore[reportUnknownMemberType]
        assert store.active_snapshot() == frozenset()

        # Other role remains blocked from the summary UID.
        entries_before_other = runtime.handler_entries
        assert (
            await _raw_service_query(
                other_node.session,
                uid=bindings.get.uid,
                contract=bindings.get.spec.contract,
                payload=resource_pb2.GetRequest(
                    resource=resource_pb2.ResourceKey(site_id=SITE_ID, resource_id="UAV-ACL-0")
                ).SerializeToString(),
            )
            == []
        )
        assert runtime.handler_entries == entries_before_other

        # A client with no certificate cannot reach the split entrypoint.
        no_cert_config = material.client_config(router.endpoint, None)
        try:
            no_cert_session = await open_session(no_cert_config)
        except zenoh.ZError:
            no_cert_session = None
        if no_cert_session is not None:
            try:
                assert (
                    await _raw_service_query(
                        no_cert_session,
                        uid=bindings.get.uid,
                        contract=bindings.get.spec.contract,
                        payload=resource_pb2.GetRequest(
                            resource=resource_pb2.ResourceKey(
                                site_id=SITE_ID,
                                resource_id="UAV-ACL-0",
                            )
                        ).SerializeToString(),
                    )
                    == []
                )
            finally:
                no_cert_session.close()  # pyright: ignore[reportUnknownMemberType]
        assert runtime.handler_entries == entries_before_other

        await runtime.close()
        assert runtime.is_closed
        assert not rm_session.is_closed()  # pyright: ignore[reportUnknownMemberType]
        assert store.active_snapshot() == frozenset()
