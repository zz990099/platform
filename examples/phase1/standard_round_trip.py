#!/usr/bin/env python3
"""Standalone Phase 1 Service, LIVE, and Action delivery example."""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Callable

import zenoh

from command_platform.contracts.v1 import compute_pb2, ping_pb2, telemetry_pb2
from command_platform_sdk import (
    ActionClient,
    ActionSpec,
    GoalContext,
    Node,
    Outcome,
    ServiceSpec,
    open_session,
    validate_uid,
)
from command_platform_sdk.platform.contract.v1 import action_pb2

PING_METHOD = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Ping"]
COMPUTE_METHOD = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Compute"]

PING_SPEC: ServiceSpec[ping_pb2.PingRequest, ping_pb2.PingReply] = ServiceSpec(
    PING_METHOD,
    ping_pb2.PingRequest,
    ping_pb2.PingReply,
)
COMPUTE_SPEC: ActionSpec[
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
] = ActionSpec(
    COMPUTE_METHOD,
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
    compute_pb2.ComputeResult,
)

type ComputeContext = GoalContext[
    compute_pb2.ComputeGoal,
    compute_pb2.ComputeFeedback,
]
type ComputeOutcome = Outcome[compute_pb2.ComputeResult]


def _client_config(endpoint: str) -> zenoh.Config:
    """Connect directly to the selected Router without scouting."""
    return zenoh.Config.from_json5(
        "{"
        'mode: "client", '
        f"connect: {{ endpoints: [{json.dumps(endpoint)}] }}, "
        "scouting: { multicast: { enabled: false }, gossip: { enabled: false } }"
        "}"
    )


async def _wait_until(predicate: Callable[[], bool], *, timeout: float = 3.0) -> None:
    """Wait for an explicit observable condition without a fixed initial delay."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise TimeoutError("condition was not met before the deadline")
        await asyncio.sleep(0.01)


async def _publish_until(
    publish: Callable[[], None],
    received: asyncio.Event,
    *,
    timeout: float = 3.0,
) -> None:
    """Publish probes until the LIVE subscriber reports delivery."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not received.is_set():
        publish()
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        try:
            await asyncio.wait_for(received.wait(), timeout=min(0.02, remaining))
        except TimeoutError:
            continue
    if not received.is_set():
        raise TimeoutError("LIVE subscriber did not receive a message")


async def _run(endpoint: str, uid_prefix: str) -> dict[str, object]:
    """Run one Service call, one LIVE delivery, and one Action Goal."""
    server_session = await open_session(_client_config(endpoint))
    client_session = await open_session(_client_config(endpoint))
    try:
        async with (
            Node("phase1-example-server", server_session) as server_node,
            Node("phase1-example-client", client_session) as client_node,
        ):
            ping_uid = f"{uid_prefix}/ping"

            async def handle_ping(request: ping_pb2.PingRequest) -> ping_pb2.PingReply:
                return ping_pb2.PingReply(message=f"pong:{request.message}")

            server_node.create_service(ping_uid, PING_SPEC, handle_ping)
            ping_client = client_node.create_client(ping_uid, PING_SPEC)
            await _wait_until(lambda: ping_client.is_matching)
            ping_reply = await ping_client.call(
                ping_pb2.PingRequest(message="delivery"),
                timeout=3.0,
            )
            assert ping_reply.message == "pong:delivery"

            telemetry_uid = f"{uid_prefix}/telemetry"
            publisher = server_node.create_publisher(telemetry_uid, telemetry_pb2.Telemetry)
            received_sequences: list[int] = []
            live_received = asyncio.Event()

            def on_telemetry(message: telemetry_pb2.Telemetry) -> None:
                received_sequences.append(message.sequence)
                if message.sequence == 2:
                    live_received.set()

            client_node.create_subscription(
                telemetry_uid,
                telemetry_pb2.Telemetry,
                on_telemetry,
            )
            await _publish_until(
                lambda: publisher.publish(
                    telemetry_pb2.Telemetry(
                        source_id="phase1-example",
                        value=1.5,
                        sequence=2,
                    )
                ),
                live_received,
            )
            assert 2 in received_sequences

            action_uid = f"{uid_prefix}/compute"

            def allow_goal(goal: compute_pb2.ComputeGoal) -> bool:
                return goal.steps > 0

            def allow_cancel(_context: ComputeContext) -> bool:
                return True

            async def execute(context: ComputeContext) -> ComputeOutcome:
                for done in range(1, context.goal.steps + 1):
                    await context.publish_feedback(compute_pb2.ComputeFeedback(done=done))
                    await asyncio.sleep(0.02)
                return Outcome.succeeded(compute_pb2.ComputeResult(done=context.goal.steps))

            server_node.create_action_server(
                action_uid,
                COMPUTE_SPEC,
                on_submit=allow_goal,
                on_cancel=allow_cancel,
                on_execute=execute,
            )
            action_client: ActionClient[
                compute_pb2.ComputeGoal,
                compute_pb2.ComputeFeedback,
                compute_pb2.ComputeResult,
            ] = client_node.create_action_client(action_uid, COMPUTE_SPEC)
            await _wait_until(lambda: action_client.is_matching)

            feedback_done: list[int] = []

            def on_feedback(feedback: compute_pb2.ComputeFeedback) -> None:
                feedback_done.append(feedback.done)

            handle = await action_client.send_goal(
                compute_pb2.ComputeGoal(steps=3),
                feedback=on_feedback,
                timeout=3.0,
            )
            if not handle.accepted:
                raise RuntimeError(f"compute Goal was rejected: {handle.reason}")
            outcome = await handle.result(timeout=5.0)
            # Feedback is best-effort LIVE. Yield only to drain callbacks that
            # have already reached the local event loop; delivery is not required.
            for _ in range(3):
                await asyncio.sleep(0)
            assert outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED
            result = outcome.result
            if result is None or result.done != 3:
                raise RuntimeError("compute Goal returned an unexpected result")
            return {
                "action_done": result.done,
                "action_feedback": feedback_done,
                "action_status": "SUCCEEDED",
                "live_sequence": 2,
                "service_reply": ping_reply.message,
            }
    finally:
        client_session.close()  # pyright: ignore[reportUnknownMemberType]
        server_session.close()  # pyright: ignore[reportUnknownMemberType]


def _parse_args() -> argparse.Namespace:
    """Parse the Router endpoint and public UID prefix."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--endpoint",
        default="tcp/127.0.0.1:7447",
        help="Zenoh Router endpoint, for example tcp/127.0.0.1:7447",
    )
    parser.add_argument(
        "--uid-prefix",
        default="phase1/example/standard",
        help="Public UID prefix used for this example",
    )
    return parser.parse_args()


def main() -> None:
    """Run the example and print one machine-readable JSON summary."""
    args = _parse_args()
    endpoint = str(args.endpoint).strip()
    if not endpoint:
        raise SystemExit("--endpoint must be non-empty")
    uid_prefix = validate_uid(str(args.uid_prefix))
    summary = asyncio.run(_run(endpoint, uid_prefix))
    print(json.dumps(summary, sort_keys=True))


if __name__ == "__main__":
    main()
