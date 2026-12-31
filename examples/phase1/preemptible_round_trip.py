#!/usr/bin/env python3
"""Standalone Phase 1 Action example using the optional SimpleActionServer."""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Callable

import zenoh

from command_platform.contracts.v1 import compute_pb2
from command_platform_action_utils import SimpleActionServer
from command_platform_sdk import (
    AcceptedGoal,
    ActionClient,
    ActionSpec,
    GoalContext,
    Node,
    Outcome,
    open_session,
    validate_uid,
)
from command_platform_sdk.platform.contract.v1 import action_pb2

COMPUTE_METHOD = compute_pb2.DESCRIPTOR.services_by_name["Calculator"].methods_by_name["Compute"]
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


async def _run(endpoint: str, uid_prefix: str) -> dict[str, object]:
    """Submit A and B through one ActionClient; only the server serializes execution."""
    server_session = await open_session(_client_config(endpoint))
    client_session = await open_session(_client_config(endpoint))
    started_first = asyncio.Event()
    active = 0
    peak_box = [0]
    events: list[str] = []
    try:
        async with (
            Node("phase1-preempt-server", server_session) as server_node,
            Node("phase1-preempt-client", client_session) as client_node,
        ):
            action_uid = f"{uid_prefix}/compute"

            async def execute(context: ComputeContext) -> ComputeOutcome:
                nonlocal active
                label = "A" if context.goal.steps == 1 else "B"
                active += 1
                peak_box[0] = max(peak_box[0], active)
                events.append(f"enter:{label}")
                try:
                    if context.goal.steps == 1:
                        started_first.set()
                        for _attempt in range(500):
                            if context.stop_requested:
                                return Outcome.aborted(
                                    "PREEMPTED",
                                    stop_reason=context.stop_reason,
                                )
                            await asyncio.sleep(0.01)
                        return Outcome.aborted("STOP_TIMEOUT")
                    for done in range(1, context.goal.steps + 1):
                        await context.publish_feedback(compute_pb2.ComputeFeedback(done=done))
                        await asyncio.sleep(0.02)
                    return Outcome.succeeded(compute_pb2.ComputeResult(done=context.goal.steps))
                finally:
                    active -= 1
                    events.append(f"exit:{label}")

            def allow_preempt(
                current: AcceptedGoal[
                    compute_pb2.ComputeGoal,
                    compute_pb2.ComputeFeedback,
                    compute_pb2.ComputeResult,
                ],
                incoming: AcceptedGoal[
                    compute_pb2.ComputeGoal,
                    compute_pb2.ComputeFeedback,
                    compute_pb2.ComputeResult,
                ],
            ) -> bool:
                return current.goal.steps == 1 and incoming.goal.steps == 2

            SimpleActionServer[
                compute_pb2.ComputeGoal,
                compute_pb2.ComputeFeedback,
                compute_pb2.ComputeResult,
            ](
                server_node,
                uid=action_uid,
                spec=COMPUTE_SPEC,
                execute=execute,
                allow_preempt=allow_preempt,
                handoff_timeout_s=2.0,
            )

            action_client: ActionClient[
                compute_pb2.ComputeGoal,
                compute_pb2.ComputeFeedback,
                compute_pb2.ComputeResult,
            ] = client_node.create_action_client(action_uid, COMPUTE_SPEC)
            await _wait_until(lambda: action_client.is_matching)

            first = await action_client.send_goal(
                compute_pb2.ComputeGoal(steps=1),
                timeout=3.0,
            )
            if not first.accepted:
                raise RuntimeError(f"first Goal was rejected: {first.reason}")
            await asyncio.wait_for(started_first.wait(), timeout=3.0)

            second = await action_client.send_goal(
                compute_pb2.ComputeGoal(steps=2),
                timeout=3.0,
            )
            if not second.accepted:
                raise RuntimeError(f"replacement Goal was rejected: {second.reason}")

            first_outcome, second_outcome = await asyncio.gather(
                first.result(timeout=5.0),
                second.result(timeout=5.0),
            )
            if first_outcome.status != action_pb2.GOAL_STATUS_ABORTED:
                raise RuntimeError("first Goal was not aborted")
            if second_outcome.status != action_pb2.GOAL_STATUS_SUCCEEDED:
                raise RuntimeError("replacement Goal did not succeed")
            if second_outcome.result is None:
                raise RuntimeError("replacement Goal returned no result")
            if peak_box[0] != 1:
                raise RuntimeError(f"execution peak was {peak_box[0]}, expected 1")
            return {
                "first_reason": first_outcome.reason,
                "first_status": "ABORTED",
                "first_stop_reason": first_outcome.stop_reason,
                "replacement_done": second_outcome.result.done,
                "replacement_status": "SUCCEEDED",
                "execution_peak": peak_box[0],
                "events": events,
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
        default="phase1/example/preempt",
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
