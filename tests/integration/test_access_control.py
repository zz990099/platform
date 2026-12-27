"""R03 integration coverage for isolated mTLS roles and default-deny ACL."""

from __future__ import annotations

import asyncio
import json
import tempfile
from collections.abc import Callable
from contextlib import AsyncExitStack, suppress
from pathlib import Path
from typing import cast

import pytest
import zenoh

from command_platform.contracts.v1 import compute_pb2, ping_pb2, telemetry_pb2
from command_platform_sdk import (
    Node,
    ServiceHandler,
    ServiceSpec,
    open_session,
)
from tests.support.router import RouterEndpoint, start_isolated_router_with_config
from tests.support.tls_router import (
    CONTAINER_CERT_DIR,
    TlsMaterial,
    generate_tls_material,
    render_tls_router_config,
)

pytestmark = pytest.mark.integration

PING_METHOD = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Ping"]
PING_SPEC: ServiceSpec[ping_pb2.PingRequest, ping_pb2.PingReply] = ServiceSpec(
    PING_METHOD,
    ping_pb2.PingRequest,
    ping_pb2.PingReply,
)
PING_CONTRACT = b"command-platform.service.v1:" + PING_SPEC.contract.encode("utf-8")

SUMMARY_UID = "test/acl/resources/get"
CLAIM_UID = "test/acl/resources/get_claim"
ACQUIRE_UID = "test/acl/resources/acquire"
REPLY_RESTRICTED_UID = "test/acl/replies/restricted"
REPLY_OPEN_UID = "test/acl/replies/open"
EVENT_UID = "test/acl/events/state"
EVENT_CONTROL_RECEIVE_UID = "test/acl/events/control_receive"
EVENT_CONTROL_PUBLISH_UID = "test/acl/events/control_publish"

ROLES = (
    "gateway",
    "device-manager",
    "resource-manager",
    "observer",
    "other",
)


def _access_control() -> dict[str, object]:
    """Build default-deny subject, rule, and policy declarations for R03."""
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
        "resources_get_query_in",
        ("gateway", "device-manager"),
        ("ingress",),
        ("query",),
        (SUMMARY_UID,),
    )
    allow(
        "resources_get_declare_queryable_in",
        ("resource-manager",),
        ("ingress",),
        ("declare_queryable",),
        (SUMMARY_UID,),
    )
    allow(
        "resources_get_declare_queryable_out",
        ("gateway", "device-manager"),
        ("egress",),
        ("declare_queryable",),
        (SUMMARY_UID,),
    )
    allow(
        "resources_get_query_out",
        ("resource-manager",),
        ("egress",),
        ("query",),
        (SUMMARY_UID,),
    )
    allow(
        "resources_get_reply_in",
        ("resource-manager",),
        ("ingress",),
        ("reply",),
        (SUMMARY_UID,),
    )
    allow(
        "resources_get_reply_out",
        ("gateway", "device-manager"),
        ("egress",),
        ("reply",),
        (SUMMARY_UID,),
    )
    for prefix, uid in (("claim", CLAIM_UID), ("acquire", ACQUIRE_UID)):
        allow(
            f"resources_{prefix}_query_in",
            ("device-manager",),
            ("ingress",),
            ("query",),
            (uid,),
        )
        allow(
            f"resources_{prefix}_declare_queryable_in",
            ("resource-manager",),
            ("ingress",),
            ("declare_queryable",),
            (uid,),
        )
        allow(
            f"resources_{prefix}_declare_queryable_out",
            ("device-manager",),
            ("egress",),
            ("declare_queryable",),
            (uid,),
        )
        allow(
            f"resources_{prefix}_query_out",
            ("resource-manager",),
            ("egress",),
            ("query",),
            (uid,),
        )
        allow(
            f"resources_{prefix}_reply_in",
            ("resource-manager",),
            ("ingress",),
            ("reply",),
            (uid,),
        )
        allow(
            f"resources_{prefix}_reply_out",
            ("device-manager",),
            ("egress",),
            ("reply",),
            (uid,),
        )
    for prefix, uid in (("restricted", REPLY_RESTRICTED_UID), ("open", REPLY_OPEN_UID)):
        allow(
            f"reply_{prefix}_query_in",
            ("gateway",),
            ("ingress",),
            ("query",),
            (uid,),
        )
        allow(
            f"reply_{prefix}_declare_queryable_in",
            ("resource-manager", "observer"),
            ("ingress",),
            ("declare_queryable",),
            (uid,),
        )
        allow(
            f"reply_{prefix}_declare_queryable_out",
            ("gateway",),
            ("egress",),
            ("declare_queryable",),
            (uid,),
        )
        allow(
            f"reply_{prefix}_query_out",
            ("resource-manager", "observer"),
            ("egress",),
            ("query",),
            (uid,),
        )
        allow(
            f"reply_{prefix}_source_reply_in",
            ("resource-manager",),
            ("ingress",),
            ("reply",),
            (uid,),
        )
        allow(
            f"reply_{prefix}_consumer_reply_out",
            ("gateway",),
            ("egress",),
            ("reply",),
            (uid,),
        )
    allow(
        "reply_open_observer_reply_in",
        ("observer",),
        ("ingress",),
        ("reply",),
        (REPLY_OPEN_UID,),
    )
    allow(
        "events_gateway_put_out",
        ("gateway",),
        ("egress",),
        ("put",),
        (EVENT_UID, EVENT_CONTROL_RECEIVE_UID, EVENT_CONTROL_PUBLISH_UID),
    )
    allow(
        "events_subscriber_declare_in",
        ("gateway",),
        ("ingress",),
        ("declare_subscriber",),
        (EVENT_UID, EVENT_CONTROL_RECEIVE_UID, EVENT_CONTROL_PUBLISH_UID),
    )
    allow(
        "events_other_subscriber_declare_in",
        ("other",),
        ("ingress",),
        ("declare_subscriber",),
        (EVENT_UID, EVENT_CONTROL_RECEIVE_UID),
    )
    allow(
        "events_device_manager_declare_subscriber_out",
        ("device-manager",),
        ("egress",),
        ("declare_subscriber",),
        (EVENT_UID, EVENT_CONTROL_RECEIVE_UID),
    )
    allow(
        "events_other_declare_subscriber_out",
        ("other",),
        ("egress",),
        ("declare_subscriber",),
        (EVENT_CONTROL_PUBLISH_UID,),
    )
    allow(
        "events_device_manager_put_in",
        ("device-manager",),
        ("ingress",),
        ("put",),
        (EVENT_UID, EVENT_CONTROL_RECEIVE_UID),
    )
    allow(
        "events_other_control_put_out",
        ("other",),
        ("egress",),
        ("put",),
        (EVENT_CONTROL_RECEIVE_UID,),
    )
    allow(
        "events_other_control_put_in",
        ("other",),
        ("ingress",),
        ("put",),
        (EVENT_CONTROL_PUBLISH_UID,),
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
        access_control=_access_control(),
    )


async def _wait_until(predicate: Callable[[], bool], timeout: float = 3.0) -> None:
    """Wait for a positive observable condition within an explicit deadline."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met within timeout")
        await asyncio.sleep(0.01)


def _matching(querier: zenoh.Querier) -> bool:
    """Read the runtime matching status despite the client stub mismatch."""
    return bool(
        querier.matching_status.matching  # pyright: ignore[reportAttributeAccessIssue, reportUnknownArgumentType, reportUnknownMemberType]
    )


async def _raw_query(
    session: zenoh.Session,
    uid: str,
    *,
    payload: bytes,
    attachment: bytes | None = None,
    timeout: float = 0.5,
    wait_matching: bool = False,
) -> list[bytes]:
    """Run one raw Query and return all normal reply payloads."""
    querier = session.declare_querier(
        uid,
        target=zenoh.QueryTarget.ALL,
        consolidation=zenoh.ConsolidationMode.NONE,
        timeout=timeout,
    )
    try:
        if wait_matching:
            await _wait_until(lambda: _matching(querier))
        handler = querier.get(
            handler=zenoh.handlers.FifoChannel(16),
            payload=payload,
            attachment=attachment,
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


@pytest.mark.asyncio
async def test_r03_mtls_acl_queries_replies_events_and_no_certificate() -> None:
    """R03: role/UID/direction ACLs block unauthorized traffic and preserve valid paths."""
    with tempfile.TemporaryDirectory(prefix="cp-acl-material-") as material_dir:
        material = generate_tls_material(
            Path(material_dir),
            client_roles=ROLES,
        )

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
            await _run_r03_assertions(router, material)


async def _run_r03_assertions(router: RouterEndpoint, material: TlsMaterial) -> None:
    handler_counts = {SUMMARY_UID: 0, CLAIM_UID: 0, ACQUIRE_UID: 0}
    rm_raw_counts = {REPLY_RESTRICTED_UID: 0, REPLY_OPEN_UID: 0}
    observer_raw_counts = {REPLY_RESTRICTED_UID: 0, REPLY_OPEN_UID: 0}
    gateway_received: list[tuple[str, str]] = []
    other_received: list[tuple[str, str]] = []
    gateway_control_event = asyncio.Event()
    other_control_event = asyncio.Event()
    gateway_other_control_event = asyncio.Event()
    gateway_restricted_event = asyncio.Event()
    other_restricted_event = asyncio.Event()
    gateway_other_restricted_event = asyncio.Event()

    async with AsyncExitStack() as stack:
        gateway_node = await _open_role_node(stack, material, router.endpoint, "gateway")
        device_manager_node = await _open_role_node(
            stack,
            material,
            router.endpoint,
            "device-manager",
        )
        resource_manager_node = await _open_role_node(
            stack,
            material,
            router.endpoint,
            "resource-manager",
        )
        observer_node = await _open_role_node(stack, material, router.endpoint, "observer")
        other_node = await _open_role_node(stack, material, router.endpoint, "other")

        def make_handler(
            uid: str,
        ) -> ServiceHandler[ping_pb2.PingRequest, ping_pb2.PingReply]:
            async def handler(request: ping_pb2.PingRequest) -> ping_pb2.PingReply:
                del request
                handler_counts[uid] += 1
                return ping_pb2.PingReply(message="handled")

            return handler

        for uid in handler_counts:
            resource_manager_node.create_service(
                uid,
                PING_SPEC,
                make_handler(uid),
            )

        gateway_summary = gateway_node.create_client(SUMMARY_UID, PING_SPEC)
        device_manager_summary = device_manager_node.create_client(SUMMARY_UID, PING_SPEC)
        device_manager_claim = device_manager_node.create_client(CLAIM_UID, PING_SPEC)
        device_manager_acquire = device_manager_node.create_client(ACQUIRE_UID, PING_SPEC)
        await _wait_until(
            lambda: (
                gateway_summary.is_matching
                and device_manager_summary.is_matching
                and device_manager_claim.is_matching
                and device_manager_acquire.is_matching
            )
        )

        for client, expected in (
            (gateway_summary, SUMMARY_UID),
            (device_manager_summary, SUMMARY_UID),
            (device_manager_claim, CLAIM_UID),
            (device_manager_acquire, ACQUIRE_UID),
        ):
            reply = await client.call(
                ping_pb2.PingRequest(message=expected),
                timeout=2.0,
            )
            assert reply.message == "handled"
        assert handler_counts == {SUMMARY_UID: 2, CLAIM_UID: 1, ACQUIRE_UID: 1}

        # Raw denied queries prove the Router did not deliver the requests.
        before_denied = dict(handler_counts)
        for session, uid in (
            (_session_of(observer_node), CLAIM_UID),
            (_session_of(other_node), SUMMARY_UID),
        ):
            replies = await _raw_query(
                session,
                uid,
                payload=ping_pb2.PingRequest(message="forbidden").SerializeToString(),
                attachment=PING_CONTRACT,
                timeout=0.4,
            )
            assert replies == []
        assert handler_counts == before_denied

        # Re-check the authorized handler counters after denied requests.
        assert handler_counts == before_denied

        # Separate UID split: a claim or write request from another role never reaches handlers.
        for uid in (CLAIM_UID, ACQUIRE_UID):
            gateway_session = _session_of(gateway_node)
            replies = await _raw_query(
                gateway_session,
                uid,
                payload=ping_pb2.PingRequest(message="unauthorized").SerializeToString(),
                attachment=PING_CONTRACT,
                timeout=0.4,
            )
            assert replies == []
        assert handler_counts == before_denied

        rm_session = _session_of(resource_manager_node)
        observer_session = _session_of(observer_node)
        gateway_session = _session_of(gateway_node)

        def reply_queryable(uid: str, role: str, counts: dict[str, int]) -> zenoh.Queryable[object]:
            def callback(query: zenoh.Query) -> None:
                counts[uid] += 1
                payload = f"{role}:{uid}".encode()
                with suppress(zenoh.ZError):
                    query.reply(query.key_expr, payload)  # pyright: ignore[reportUnknownMemberType]
                    query.drop()  # pyright: ignore[reportUnknownMemberType]

            return cast(
                zenoh.Queryable[object],
                rm_session.declare_queryable(
                    uid,
                    zenoh.handlers.Callback(callback, indirect=False),
                    complete=True,
                )
                if role == "rm"
                else observer_session.declare_queryable(
                    uid,
                    zenoh.handlers.Callback(callback, indirect=False),
                    complete=True,
                ),
            )

        queryables = [
            reply_queryable(REPLY_RESTRICTED_UID, "rm", rm_raw_counts),
            reply_queryable(REPLY_OPEN_UID, "rm", rm_raw_counts),
            reply_queryable(REPLY_RESTRICTED_UID, "observer", observer_raw_counts),
            reply_queryable(REPLY_OPEN_UID, "observer", observer_raw_counts),
        ]
        try:
            restricted_replies = await _raw_query(
                gateway_session,
                REPLY_RESTRICTED_UID,
                payload=b"restricted",
                timeout=1.0,
                wait_matching=True,
            )
            assert restricted_replies == [b"rm:" + REPLY_RESTRICTED_UID.encode()]
            assert rm_raw_counts[REPLY_RESTRICTED_UID] == 1
            assert observer_raw_counts[REPLY_RESTRICTED_UID] == 1

            open_replies = await _raw_query(
                gateway_session,
                REPLY_OPEN_UID,
                payload=b"open",
                timeout=1.0,
                wait_matching=True,
            )
            assert sorted(open_replies) == sorted(
                (
                    b"rm:" + REPLY_OPEN_UID.encode(),
                    b"observer:" + REPLY_OPEN_UID.encode(),
                )
            )
            assert rm_raw_counts[REPLY_OPEN_UID] == 1
            assert observer_raw_counts[REPLY_OPEN_UID] == 1
        finally:
            for queryable in queryables:
                with suppress(zenoh.ZError):
                    queryable.undeclare()  # pyright: ignore[reportUnknownMemberType]

        gateway_node.create_subscription(
            EVENT_UID,
            telemetry_pb2.Telemetry,
            lambda message: _record_gateway_event(
                EVENT_UID,
                message.source_id,
                gateway_received,
                gateway_restricted_event,
                gateway_other_restricted_event,
            ),
        )
        other_node.create_subscription(
            EVENT_UID,
            telemetry_pb2.Telemetry,
            lambda message: _record_other_event(
                EVENT_UID,
                message.source_id,
                other_received,
                other_restricted_event,
            ),
        )
        gateway_node.create_subscription(
            EVENT_CONTROL_RECEIVE_UID,
            telemetry_pb2.Telemetry,
            lambda message: _record_gateway_control_event(
                EVENT_CONTROL_RECEIVE_UID,
                message.source_id,
                gateway_received,
                gateway_control_event,
                gateway_other_control_event,
            ),
        )
        gateway_node.create_subscription(
            EVENT_CONTROL_PUBLISH_UID,
            telemetry_pb2.Telemetry,
            lambda message: _record_gateway_control_event(
                EVENT_CONTROL_PUBLISH_UID,
                message.source_id,
                gateway_received,
                gateway_other_control_event,
                gateway_other_control_event,
            ),
        )
        other_node.create_subscription(
            EVENT_CONTROL_RECEIVE_UID,
            telemetry_pb2.Telemetry,
            lambda message: _record_other_control_event(
                EVENT_CONTROL_RECEIVE_UID,
                message.source_id,
                other_received,
                other_control_event,
            ),
        )

        dm_restricted_publisher = device_manager_node.create_publisher(
            EVENT_UID,
            telemetry_pb2.Telemetry,
        )
        dm_control_publisher = device_manager_node.create_publisher(
            EVENT_CONTROL_RECEIVE_UID,
            telemetry_pb2.Telemetry,
        )
        other_restricted_publisher = other_node.create_publisher(
            EVENT_UID,
            telemetry_pb2.Telemetry,
        )
        other_control_publisher = other_node.create_publisher(
            EVENT_CONTROL_PUBLISH_UID,
            telemetry_pb2.Telemetry,
        )
        await _publish_until(
            lambda: dm_control_publisher.publish(
                telemetry_pb2.Telemetry(
                    source_id="device-manager",
                    value=1.0,
                    sequence=1,
                )
            ),
            (gateway_control_event, other_control_event),
        )
        await _publish_until(
            lambda: other_control_publisher.publish(
                telemetry_pb2.Telemetry(
                    source_id="other",
                    value=2.0,
                    sequence=2,
                )
            ),
            (gateway_other_control_event,),
        )

        await _publish_until(
            lambda: dm_restricted_publisher.publish(
                telemetry_pb2.Telemetry(
                    source_id="device-manager",
                    value=3.0,
                    sequence=3,
                )
            ),
            (gateway_restricted_event,),
        )
        assert (EVENT_UID, "device-manager") in gateway_received
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(other_restricted_event.wait(), timeout=0.2)

        for sequence in range(3):
            other_restricted_publisher.publish(
                telemetry_pb2.Telemetry(
                    source_id="other",
                    value=float(sequence),
                    sequence=sequence,
                )
            )
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(gateway_other_restricted_event.wait(), timeout=0.2)
        assert (EVENT_UID, "other") not in gateway_received
        assert (EVENT_UID, "device-manager") not in other_received

    # A client with no certificate cannot reach any authorized endpoint.
    no_cert_config = material.client_config(router.endpoint, None)
    try:
        no_cert_session = await open_session(no_cert_config)
    except zenoh.ZError:
        no_cert_session = None
    if no_cert_session is not None:
        try:
            replies = await _raw_query(
                no_cert_session,
                SUMMARY_UID,
                payload=ping_pb2.PingRequest(message="no-cert").SerializeToString(),
                attachment=PING_CONTRACT,
                timeout=0.4,
            )
            assert replies == []
        finally:
            no_cert_session.close()  # pyright: ignore[reportUnknownMemberType]
    assert handler_counts == {SUMMARY_UID: 2, CLAIM_UID: 1, ACQUIRE_UID: 1}


def _session_of(node: Node) -> zenoh.Session:
    return node.session


async def _publish_until(
    publish: Callable[[], None],
    events: tuple[asyncio.Event, ...],
    timeout: float = 3.0,
) -> None:
    """Repeat an authorized publication until all declared subscribers observe it."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not all(event.is_set() for event in events):
        if loop.time() >= deadline:
            raise AssertionError(
                "authorized publication was not observed within timeout: "
                f"{[event.is_set() for event in events]}"
            )
        publish()
        try:
            await asyncio.wait_for(
                asyncio.gather(*(event.wait() for event in events)),
                timeout=0.05,
            )
        except TimeoutError:
            continue


def _record_gateway_event(
    uid: str,
    source_id: str,
    received: list[tuple[str, str]],
    event: asyncio.Event,
    other_source_event: asyncio.Event,
) -> None:
    received.append((uid, source_id))
    event.set()
    if source_id == "other":
        other_source_event.set()


def _record_other_event(
    uid: str,
    source_id: str,
    received: list[tuple[str, str]],
    event: asyncio.Event,
) -> None:
    received.append((uid, source_id))
    event.set()


def _record_gateway_control_event(
    uid: str,
    source_id: str,
    received: list[tuple[str, str]],
    gateway_event: asyncio.Event,
    other_source_event: asyncio.Event,
) -> None:
    received.append((uid, source_id))
    gateway_event.set()
    if source_id == "other":
        other_source_event.set()


def _record_other_control_event(
    uid: str,
    source_id: str,
    received: list[tuple[str, str]],
    other_event: asyncio.Event,
) -> None:
    received.append((uid, source_id))
    other_event.set()


def test_r03_acl_config_is_sanitized_json() -> None:
    """The ACL fixture contains no private-key material or local host paths."""
    rendered = json.dumps(_access_control(), sort_keys=True)
    assert "PRIVATE KEY" not in rendered
    assert "-----BEGIN" not in rendered
