"""Test-only Action Client worker for P4-04 multi-process acceptance."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from collections.abc import Callable
from contextlib import suppress
from importlib.metadata import version
from pathlib import Path
from typing import Literal, cast
from uuid import uuid4

import zenoh

from command_platform.common.v1 import geometry_pb2, task_pb2
from command_platform.devices.v1 import navigation_pb2
from command_platform.resources.v1 import resource_pb2
from command_platform.resources.v1.bindings import (
    RESOURCE_SERVICE_BINDINGS,
    validate_acquire_response,
    validate_get_claim_response,
    validate_get_resource_response,
    validate_release_response,
)
from command_platform_sdk import (
    ActionClient,
    ActionSpec,
    GoalHandle,
    Node,
    Outcome,
    ServiceClient,
    action_endpoints,
    open_session,
)
from command_platform_sdk.platform.contract.v1 import action_pb2

Scenario = Literal["a4_09_a4_10", "a4_03_fault", "a7_05_dual_claims"]

SITE_ID = "site-a"
NAVIGATE_UID = "navigation/navigate"
ALT_NAVIGATE_UID = "test/navigate"
DEVICE_A = "UAV-001"
DEVICE_B = "UAV-002"
_NAVIGATION_METHODS = navigation_pb2.DESCRIPTOR.services_by_name["Navigation"].methods_by_name
NAVIGATE_SPEC: ActionSpec[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
] = ActionSpec(
    _NAVIGATION_METHODS["Navigate"],
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
)

type _NavigateClient = ActionClient[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
]
type _NavigateHandle = GoalHandle[
    navigation_pb2.NavigateGoal,
    navigation_pb2.NavigateFeedback,
    navigation_pb2.NavigateResult,
]

_ACQUIRE_STATUS = {
    int(resource_pb2.AcquireResponse.STATUS_UNSPECIFIED): "UNSPECIFIED",
    int(resource_pb2.AcquireResponse.STATUS_GRANTED): "GRANTED",
    int(resource_pb2.AcquireResponse.STATUS_BUSY): "BUSY",
    int(resource_pb2.AcquireResponse.STATUS_CLOSED): "CLOSED",
}
_RELEASE_STATUS = {
    int(resource_pb2.ReleaseResponse.STATUS_UNSPECIFIED): "UNSPECIFIED",
    int(resource_pb2.ReleaseResponse.STATUS_RELEASED): "RELEASED",
    int(resource_pb2.ReleaseResponse.STATUS_MISMATCH): "MISMATCH",
}
_GET_STATUS = {
    int(resource_pb2.GetResponse.STATUS_UNSPECIFIED): "UNSPECIFIED",
    int(resource_pb2.GetResponse.STATUS_FREE): "FREE",
    int(resource_pb2.GetResponse.STATUS_OCCUPIED): "OCCUPIED",
    int(resource_pb2.GetResponse.STATUS_GRANTED): "GRANTED",
    int(resource_pb2.GetResponse.STATUS_BUSY): "BUSY",
    int(resource_pb2.GetResponse.STATUS_CLOSED): "CLOSED",
    int(resource_pb2.GetResponse.STATUS_NOT_FOUND): "NOT_FOUND",
}
_GOAL_STATUS = {
    int(action_pb2.GOAL_STATUS_UNSPECIFIED): "UNSPECIFIED",
    int(action_pb2.GOAL_STATUS_ACCEPTED): "ACCEPTED",
    int(action_pb2.GOAL_STATUS_EXECUTING): "EXECUTING",
    int(action_pb2.GOAL_STATUS_CANCELING): "CANCELING",
    int(action_pb2.GOAL_STATUS_SUCCEEDED): "SUCCEEDED",
    int(action_pb2.GOAL_STATUS_CANCELED): "CANCELED",
    int(action_pb2.GOAL_STATUS_ABORTED): "ABORTED",
}


def _status_name(statuses: dict[int, str], value: int) -> str:
    return statuses.get(int(value), f"UNKNOWN_{int(value)}")


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _client_config(endpoint: str) -> zenoh.Config:
    config: dict[str, object] = {
        "mode": "client",
        "connect": {"endpoints": [endpoint]},
        "scouting": {
            "multicast": {"enabled": False},
            "gossip": {"enabled": False},
        },
    }
    return zenoh.Config.from_json5(json.dumps(config))


def _atomic_write_json(path: Path, payload: dict[str, object]) -> None:
    rendered = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    if any(
        marker in rendered
        for marker in ("BEGIN PRIVATE KEY", "BEGIN RSA PRIVATE KEY", "connect_private_key")
    ):
        raise AssertionError("worker output contains a private-key marker")
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(rendered, encoding="utf-8")
    temporary.replace(path)


async def _wait_for_file(path: Path, *, timeout: float = 20.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not path.is_file():
        if loop.time() >= deadline:
            raise TimeoutError(f"timed out waiting for barrier file {path.name}")
        await asyncio.sleep(0.01)


async def _wait_until(predicate: Callable[[], bool], *, timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met before timeout")
        await asyncio.sleep(0.01)


def _claim(
    *,
    device_id: str,
    task_id: str,
    claim_id: str,
) -> resource_pb2.Claim:
    return resource_pb2.Claim(
        resource=resource_pb2.ResourceKey(site_id=SITE_ID, resource_id=device_id),
        task_id=task_id,
        claim_id=claim_id,
    )


def _goal(
    *,
    task_id: str,
    device_id: str,
    x: float,
    y: float,
    speed_mps: float = 1.0,
) -> navigation_pb2.NavigateGoal:
    frame_id = "map2" if device_id == DEVICE_A else "map1"
    return navigation_pb2.NavigateGoal(
        header=task_pb2.TaskHeader(task_id=task_id),
        device_id=device_id,
        target=geometry_pb2.Position(
            local=geometry_pb2.LocalPosition(
                frame_id=frame_id,
                x=x,
                y=y,
                z=0.0,
            )
        ),
        speed_mps=speed_mps,
    )


def _goal_record(
    *,
    label: str,
    endpoint: str,
    task_id: str,
    device_id: str,
    handle: _NavigateHandle,
) -> dict[str, object]:
    return {
        "label": label,
        "endpoint": endpoint,
        "task_id": task_id,
        "device_id": device_id,
        "goal_id": str(handle.goal_id),
        "claim_id": str(handle.goal_id),
    }


def _finish_goal_record(
    record: dict[str, object],
    outcome: Outcome[navigation_pb2.NavigateResult],
) -> dict[str, object]:
    record["status"] = _status_name(_GOAL_STATUS, outcome.status)
    record["reason"] = outcome.reason
    record["stop_reason"] = outcome.stop_reason
    return record


class _ResourceClient:
    """Client-side Resource Service calls used by the simulated Task Control."""

    def __init__(self, node: Node) -> None:
        bindings = RESOURCE_SERVICE_BINDINGS
        self._acquire: ServiceClient[
            resource_pb2.AcquireRequest,
            resource_pb2.AcquireResponse,
        ] = node.create_client(bindings.acquire.uid, bindings.acquire.spec)
        self._release: ServiceClient[
            resource_pb2.ReleaseRequest,
            resource_pb2.ReleaseResponse,
        ] = node.create_client(bindings.release.uid, bindings.release.spec)
        self._withdraw: ServiceClient[
            resource_pb2.WithdrawRequest,
            resource_pb2.WithdrawResponse,
        ] = node.create_client(bindings.withdraw.uid, bindings.withdraw.spec)
        self._get: ServiceClient[resource_pb2.GetRequest, resource_pb2.GetResponse] = (
            node.create_client(bindings.get.uid, bindings.get.spec)
        )
        self._get_claim: ServiceClient[resource_pb2.GetRequest, resource_pb2.GetResponse] = (
            node.create_client(bindings.get_claim.uid, bindings.get_claim.spec)
        )

    @property
    def is_matching(self) -> bool:
        return all(
            (
                self._acquire.is_matching,
                self._release.is_matching,
                self._withdraw.is_matching,
                self._get.is_matching,
                self._get_claim.is_matching,
            )
        )

    async def acquire(self, claim: resource_pb2.Claim) -> int:
        response = await self._acquire.call(
            resource_pb2.AcquireRequest(claim=claim),
            timeout=5.0,
        )
        return int(validate_acquire_response(response).status)

    async def release(self, claim: resource_pb2.Claim) -> int:
        response = await self._release.call(
            resource_pb2.ReleaseRequest(claim=claim),
            timeout=5.0,
        )
        return int(validate_release_response(response).status)

    async def get_claim(self, claim: resource_pb2.Claim) -> int:
        response = await self._get_claim.call(
            resource_pb2.GetRequest(claim=claim),
            timeout=5.0,
        )
        return int(validate_get_claim_response(response).status)

    async def get_resource(self, device_id: str) -> dict[str, object]:
        response = await self._get.call(
            resource_pb2.GetRequest(
                resource=resource_pb2.ResourceKey(
                    site_id=SITE_ID,
                    resource_id=device_id,
                )
            ),
            timeout=5.0,
        )
        validated = validate_get_resource_response(response)
        snapshot: dict[str, object] = {
            "status": _status_name(_GET_STATUS, validated.status),
        }
        if validated.HasField("owner_task_id"):
            snapshot["owner_task_id"] = validated.owner_task_id
        if validated.HasField("ref_count"):
            snapshot["ref_count"] = validated.ref_count
        return snapshot


def _matching(querier: zenoh.Querier) -> bool:
    return bool(
        querier.matching_status.matching  # pyright: ignore[reportAttributeAccessIssue, reportUnknownArgumentType, reportUnknownMemberType]
    )


async def _raw_query(
    session: zenoh.Session,
    uid: str,
    payload: bytes,
    *,
    timeout: float = 3.0,
) -> list[tuple[bool, bytes]]:
    querier = session.declare_querier(
        uid,
        target=zenoh.QueryTarget.ALL,
        consolidation=zenoh.ConsolidationMode.NONE,
        timeout=timeout,
    )
    try:
        await _wait_until(lambda: _matching(querier))
        token = zenoh.CancellationToken()
        handler = querier.get(
            handler=zenoh.handlers.FifoChannel(8),
            payload=payload,
            cancellation_token=token,  # pyright: ignore[reportArgumentType]
        )

        def read() -> list[tuple[bool, bytes]]:
            replies: list[tuple[bool, bytes]] = []
            while True:
                try:
                    reply = handler.recv()
                except zenoh.ZError:
                    return replies
                sample = reply.ok
                if sample is not None:
                    replies.append((True, bytes(sample.payload)))
                    continue
                error = reply.err
                if error is not None:
                    replies.append((False, bytes(error.payload)))

        return await asyncio.to_thread(read)
    finally:
        with suppress(zenoh.ZError):
            querier.undeclare()  # pyright: ignore[reportUnknownMemberType]


async def _replay_conflict_goal(
    *,
    session: zenoh.Session,
    endpoint_uid: str,
    goal: navigation_pb2.NavigateGoal,
    handle: _NavigateHandle,
) -> dict[str, object]:
    endpoints = action_endpoints(endpoint_uid)
    submit_payload = action_pb2.SubmitRequest(
        goal_id=str(handle.goal_id),
        contract=NAVIGATE_SPEC.contract,
        payload=goal.SerializeToString(),
    ).SerializeToString()
    submit_replies = await _raw_query(session, endpoints.submit, submit_payload)
    _require(len(submit_replies) == 1 and submit_replies[0][0], "duplicate submit was not accepted")
    submit_reply = action_pb2.SubmitReply.FromString(submit_replies[0][1])
    _require(
        submit_reply.decision == action_pb2.SUBMIT_DECISION_ACCEPTED,
        "duplicate submit did not keep original admission",
    )
    _require(submit_reply.reason == "DUPLICATE", "duplicate submit did not report DUPLICATE")

    result_payload = action_pb2.GetResultRequest(
        goal_id=str(handle.goal_id),
        contract=NAVIGATE_SPEC.contract,
    ).SerializeToString()
    result_replies = await _raw_query(session, endpoints.get_result, result_payload)
    _require(len(result_replies) == 1 and result_replies[0][0], "duplicate result was unavailable")
    result_reply = action_pb2.GetResultReply.FromString(result_replies[0][1])
    _require(
        result_reply.WhichOneof("outcome") == "result",
        "duplicate get_result did not return a terminal result",
    )
    terminal = result_reply.result
    _require(terminal.status == action_pb2.GOAL_STATUS_ABORTED, "duplicate result changed status")
    _require(terminal.reason == "DEVICE_BUSY", "duplicate result changed conflict reason")
    return {
        "submit_decision": "ACCEPTED",
        "submit_reason": "DUPLICATE",
        "result_status": "ABORTED",
        "result_reason": "DEVICE_BUSY",
    }


async def _wait_entered(control_dir: Path, handle: _NavigateHandle) -> None:
    await _wait_for_file(control_dir / f"entered-{handle.goal_id}.json")


def _release_goal(control_dir: Path, handle: _NavigateHandle) -> None:
    _atomic_write_json(
        control_dir / f"release-{handle.goal_id}.json",
        {"goal_id": str(handle.goal_id), "released": True},
    )


async def _send(
    client: _NavigateClient,
    *,
    label: str,
    endpoint: str,
    task_id: str,
    device_id: str,
    x: float,
    y: float,
) -> tuple[_NavigateHandle, dict[str, object], navigation_pb2.NavigateGoal]:
    goal = _goal(
        task_id=task_id,
        device_id=device_id,
        x=x,
        y=y,
    )
    handle = await client.send_goal(goal, timeout=3.0)
    _require(handle.accepted, f"goal {label} was not accepted")
    record = _goal_record(
        label=label,
        endpoint=endpoint,
        task_id=task_id,
        device_id=device_id,
        handle=handle,
    )
    return handle, record, goal


async def _run_a4_09(
    *,
    control_dir: Path,
    session: zenoh.Session,
    nav_client: _NavigateClient,
    alt_client: _NavigateClient,
    resources: _ResourceClient,
) -> dict[str, object]:
    goals: list[dict[str, object]] = []
    parents: list[dict[str, object]] = []
    steps: list[str] = []
    ref_counts: list[int] = []

    async def wait_entered(handle: _NavigateHandle) -> None:
        await _wait_entered(control_dir, handle)

    async def result_for(
        handle: _NavigateHandle,
        record: dict[str, object],
    ) -> Outcome[navigation_pb2.NavigateResult]:
        outcome = await handle.result(timeout=10.0)
        _finish_goal_record(record, outcome)
        return outcome

    # Round 1: same endpoint without a parent claim; 2 -> 1 -> 0.
    a, a_record, _ = await _send(
        nav_client,
        label="a-same",
        endpoint=NAVIGATE_UID,
        task_id="t1-same",
        device_id=DEVICE_A,
        x=10.3,
        y=5.0,
    )
    goals.append(a_record)
    a_result = asyncio.create_task(a.result(timeout=10.0))
    await wait_entered(a)
    a_claim = _claim(device_id=DEVICE_A, task_id="t1-same", claim_id=str(a.goal_id))
    _require(
        await resources.get_claim(a_claim) == resource_pb2.GetResponse.STATUS_GRANTED,
        "A claim was not granted",
    )
    occupancy = await resources.get_resource(DEVICE_A)
    _require(occupancy.get("status") == "OCCUPIED", "A did not occupy the device")
    _require(occupancy.get("owner_task_id") == "t1-same", "A owner mismatch")
    _require(occupancy.get("ref_count") == 1, "A claim count was not one")
    ref_counts.append(1)

    b, b_record, _ = await _send(
        nav_client,
        label="b-same",
        endpoint=NAVIGATE_UID,
        task_id="t1-same",
        device_id=DEVICE_A,
        x=10.2,
        y=5.0,
    )
    goals.append(b_record)
    b_result = asyncio.create_task(b.result(timeout=10.0))
    await wait_entered(b)
    _require(a.goal_id != b.goal_id, "same-task goals reused a UUID")
    b_claim = _claim(device_id=DEVICE_A, task_id="t1-same", claim_id=str(b.goal_id))
    _require(
        await resources.get_claim(b_claim) == resource_pb2.GetResponse.STATUS_GRANTED,
        "B claim was not granted",
    )
    occupancy = await resources.get_resource(DEVICE_A)
    _require(occupancy.get("ref_count") == 2, "same-task claims were not counted independently")
    ref_counts.append(2)

    c, c_record, c_goal = await _send(
        nav_client,
        label="c-same-busy",
        endpoint=NAVIGATE_UID,
        task_id="t2-same",
        device_id=DEVICE_A,
        x=10.35,
        y=5.0,
    )
    goals.append(c_record)
    c_result = await result_for(c, c_record)
    _require(c_result.status == action_pb2.GOAL_STATUS_ABORTED, "C was not aborted")
    _require(c_result.reason == "DEVICE_BUSY", "C did not report DEVICE_BUSY")
    c_claim = _claim(device_id=DEVICE_A, task_id="t2-same", claim_id=str(c.goal_id))
    _require(
        await resources.get_claim(c_claim) == resource_pb2.GetResponse.STATUS_BUSY,
        "C conflict decision was not retained",
    )
    occupancy = await resources.get_resource(DEVICE_A)
    _require(occupancy.get("ref_count") == 2, "C changed the owner's claim count")
    ref_counts.append(2)

    cancel_reply = await a.cancel(timeout=3.0)
    _require(
        cancel_reply.decision == action_pb2.CANCEL_DECISION_ACCEPTED,
        "A cancel was not accepted",
    )
    _release_goal(control_dir, a)
    a_outcome = await a_result
    _finish_goal_record(a_record, a_outcome)
    _require(a_outcome.status == action_pb2.GOAL_STATUS_CANCELED, "A was not canceled")
    _require(a_outcome.reason == "USER_CANCEL", "A cancel reason mismatch")
    _require(
        await resources.get_claim(a_claim) == resource_pb2.GetResponse.STATUS_CLOSED,
        "A claim stayed active after cancel",
    )
    _require(
        await resources.get_claim(b_claim) == resource_pb2.GetResponse.STATUS_GRANTED,
        "A cancel removed B's claim",
    )
    occupancy = await resources.get_resource(DEVICE_A)
    _require(occupancy.get("ref_count") == 1, "A release did not leave exactly B")
    ref_counts.append(1)
    steps.append("a4-09-same-cancel-a-kept-b")

    _release_goal(control_dir, b)
    b_outcome = await b_result
    _finish_goal_record(b_record, b_outcome)
    _require(b_outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED, "B did not continue to success")
    occupancy = await resources.get_resource(DEVICE_A)
    _require(occupancy.get("status") == "FREE", "device did not become FREE after B")
    ref_counts.append(0)
    replay_c = await _replay_conflict_goal(
        session=session,
        endpoint_uid=NAVIGATE_UID,
        goal=c_goal,
        handle=c,
    )
    steps.append("a4-09-same-replayed-c")

    d, d_record, _ = await _send(
        nav_client,
        label="d-same-new-owner",
        endpoint=NAVIGATE_UID,
        task_id="t2-same",
        device_id=DEVICE_A,
        x=10.4,
        y=5.0,
    )
    goals.append(d_record)
    d_outcome = await result_for(d, d_record)
    _require(d_outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED, "T2's new claim did not succeed")
    occupancy = await resources.get_resource(DEVICE_A)
    _require(occupancy.get("status") == "FREE", "device stayed occupied after T2's new claim")
    steps.append("a4-09-same-new-owner-succeeded")

    # Round 2: cross endpoint with parent released first; 3 -> 2 -> 1 -> 0.
    parent_one = _claim(
        device_id=DEVICE_A,
        task_id="t1-cross",
        claim_id=str(uuid4()),
    )
    _require(
        await resources.acquire(parent_one) == resource_pb2.AcquireResponse.STATUS_GRANTED,
        "parent one was not granted",
    )
    parents.append(
        {
            "label": "parent-one",
            "task_id": parent_one.task_id,
            "device_id": DEVICE_A,
            "claim_id": parent_one.claim_id,
        }
    )
    occupancy = await resources.get_resource(DEVICE_A)
    _require(occupancy.get("ref_count") == 1, "parent one was not counted")
    ref_counts.append(1)

    cross_a, cross_a_record, _ = await _send(
        nav_client,
        label="a-cross-parent-first",
        endpoint=NAVIGATE_UID,
        task_id="t1-cross",
        device_id=DEVICE_A,
        x=10.3,
        y=5.0,
    )
    goals.append(cross_a_record)
    cross_a_result = asyncio.create_task(cross_a.result(timeout=10.0))
    cross_b, cross_b_record, _ = await _send(
        alt_client,
        label="b-cross-parent-first",
        endpoint=ALT_NAVIGATE_UID,
        task_id="t1-cross",
        device_id=DEVICE_A,
        x=10.2,
        y=5.0,
    )
    goals.append(cross_b_record)
    cross_b_result = asyncio.create_task(cross_b.result(timeout=10.0))
    await wait_entered(cross_a)
    await wait_entered(cross_b)
    _require(cross_a.goal_id != cross_b.goal_id, "cross-endpoint goals reused a UUID")
    cross_a_claim = _claim(
        device_id=DEVICE_A,
        task_id="t1-cross",
        claim_id=str(cross_a.goal_id),
    )
    cross_b_claim = _claim(
        device_id=DEVICE_A,
        task_id="t1-cross",
        claim_id=str(cross_b.goal_id),
    )
    _require(
        await resources.get_claim(cross_a_claim) == resource_pb2.GetResponse.STATUS_GRANTED,
        "cross A claim was not granted",
    )
    _require(
        await resources.get_claim(cross_b_claim) == resource_pb2.GetResponse.STATUS_GRANTED,
        "cross B claim was not granted",
    )
    occupancy = await resources.get_resource(DEVICE_A)
    _require(occupancy.get("ref_count") == 3, "parent plus two children were not counted")
    ref_counts.append(3)

    _require(
        await resources.release(parent_one) == resource_pb2.ReleaseResponse.STATUS_RELEASED,
        "parent one was not released first",
    )
    occupancy = await resources.get_resource(DEVICE_A)
    _require(occupancy.get("ref_count") == 2, "parent release did not preserve both children")
    ref_counts.append(2)

    cross_c, cross_c_record, cross_c_goal = await _send(
        alt_client,
        label="c-cross-busy",
        endpoint=ALT_NAVIGATE_UID,
        task_id="t2-cross",
        device_id=DEVICE_A,
        x=10.35,
        y=5.0,
    )
    goals.append(cross_c_record)
    cross_c_outcome = await result_for(cross_c, cross_c_record)
    _require(cross_c_outcome.reason == "DEVICE_BUSY", "cross T2 was not rejected BUSY")
    cross_c_claim = _claim(
        device_id=DEVICE_A,
        task_id="t2-cross",
        claim_id=str(cross_c.goal_id),
    )
    _require(
        await resources.get_claim(cross_c_claim) == resource_pb2.GetResponse.STATUS_BUSY,
        "cross conflict decision was not retained",
    )
    occupancy = await resources.get_resource(DEVICE_A)
    _require(occupancy.get("ref_count") == 2, "cross T2 changed claim count")

    cancel_reply = await cross_a.cancel(timeout=3.0)
    _require(
        cancel_reply.decision == action_pb2.CANCEL_DECISION_ACCEPTED,
        "cross A cancel was not accepted",
    )
    _release_goal(control_dir, cross_a)
    cross_a_outcome = await cross_a_result
    _finish_goal_record(cross_a_record, cross_a_outcome)
    _require(cross_a_outcome.status == action_pb2.GOAL_STATUS_CANCELED, "cross A was not canceled")
    _require(
        await resources.get_claim(cross_b_claim) == resource_pb2.GetResponse.STATUS_GRANTED,
        "cross A cancel removed B's claim",
    )
    occupancy = await resources.get_resource(DEVICE_A)
    _require(occupancy.get("ref_count") == 1, "cross A release did not leave only B")
    ref_counts.append(1)

    _release_goal(control_dir, cross_b)
    cross_b_outcome = await cross_b_result
    _finish_goal_record(cross_b_record, cross_b_outcome)
    _require(
        cross_b_outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED,
        "cross B did not continue to success",
    )
    occupancy = await resources.get_resource(DEVICE_A)
    _require(occupancy.get("status") == "FREE", "device did not become FREE after cross B")
    ref_counts.append(0)
    cross_replay = await _replay_conflict_goal(
        session=session,
        endpoint_uid=ALT_NAVIGATE_UID,
        goal=cross_c_goal,
        handle=cross_c,
    )
    caretaker, caretaker_record, _ = await _send(
        alt_client,
        label="d-cross-new-owner",
        endpoint=ALT_NAVIGATE_UID,
        task_id="t2-cross",
        device_id=DEVICE_A,
        x=10.4,
        y=5.0,
    )
    goals.append(caretaker_record)
    caretaker_outcome = await result_for(caretaker, caretaker_record)
    _require(
        caretaker_outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED,
        "cross T2's new claim did not succeed",
    )
    steps.append("a4-09-cross-parent-first-complete")

    # Round 3: cross endpoint with children released before parent; 3 -> 2 -> 1 -> 0.
    parent_two = _claim(
        device_id=DEVICE_A,
        task_id="t1-children",
        claim_id=str(uuid4()),
    )
    _require(
        await resources.acquire(parent_two) == resource_pb2.AcquireResponse.STATUS_GRANTED,
        "parent two was not granted",
    )
    parents.append(
        {
            "label": "parent-two",
            "task_id": parent_two.task_id,
            "device_id": DEVICE_A,
            "claim_id": parent_two.claim_id,
        }
    )
    ref_counts.append(1)
    child_a, child_a_record, _ = await _send(
        nav_client,
        label="a-cross-children-first",
        endpoint=NAVIGATE_UID,
        task_id="t1-children",
        device_id=DEVICE_A,
        x=10.3,
        y=5.0,
    )
    goals.append(child_a_record)
    child_a_result = asyncio.create_task(child_a.result(timeout=10.0))
    child_b, child_b_record, _ = await _send(
        alt_client,
        label="b-cross-children-first",
        endpoint=ALT_NAVIGATE_UID,
        task_id="t1-children",
        device_id=DEVICE_A,
        x=10.2,
        y=5.0,
    )
    goals.append(child_b_record)
    child_b_result = asyncio.create_task(child_b.result(timeout=10.0))
    await wait_entered(child_a)
    await wait_entered(child_b)
    occupancy = await resources.get_resource(DEVICE_A)
    _require(occupancy.get("ref_count") == 3, "parent two plus children were not counted")
    ref_counts.append(3)

    cancel_reply = await child_a.cancel(timeout=3.0)
    _require(
        cancel_reply.decision == action_pb2.CANCEL_DECISION_ACCEPTED,
        "children-first A cancel was not accepted",
    )
    _release_goal(control_dir, child_a)
    child_a_outcome = await child_a_result
    _finish_goal_record(child_a_record, child_a_outcome)
    _require(
        child_a_outcome.status == action_pb2.GOAL_STATUS_CANCELED,
        "children-first A was not canceled",
    )
    occupancy = await resources.get_resource(DEVICE_A)
    _require(occupancy.get("ref_count") == 2, "children-first A release did not keep P and B")
    ref_counts.append(2)

    _release_goal(control_dir, child_b)
    child_b_outcome = await child_b_result
    _finish_goal_record(child_b_record, child_b_outcome)
    _require(
        child_b_outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED,
        "children-first B did not succeed",
    )
    occupancy = await resources.get_resource(DEVICE_A)
    _require(occupancy.get("ref_count") == 1, "children-first B release did not keep parent")
    _require(
        occupancy.get("owner_task_id") == "t1-children",
        "children-first owner changed before parent release",
    )
    ref_counts.append(1)
    _require(
        await resources.release(parent_two) == resource_pb2.ReleaseResponse.STATUS_RELEASED,
        "parent two was not released",
    )
    occupancy = await resources.get_resource(DEVICE_A)
    _require(occupancy.get("status") == "FREE", "children-first final release was not FREE")
    ref_counts.append(0)
    steps.append("a4-09-cross-children-first-complete")

    return {
        "goals": goals,
        "parents": parents,
        "ref_counts": ref_counts,
        "same_endpoint_replay": replay_c,
        "cross_endpoint_replay": cross_replay,
        "steps": steps,
    }


async def _run_a4_10(
    *,
    control_dir: Path,
    nav_client: _NavigateClient,
    resources: _ResourceClient,
) -> dict[str, object]:
    goals: list[dict[str, object]] = []
    steps: list[str] = []

    a, a_record, _ = await _send(
        nav_client,
        label="a-device-a",
        endpoint=NAVIGATE_UID,
        task_id="t1-devices",
        device_id=DEVICE_A,
        x=10.3,
        y=5.0,
    )
    goals.append(a_record)
    a_result = asyncio.create_task(a.result(timeout=10.0))
    await _wait_entered(control_dir, a)
    occupancy_a = await resources.get_resource(DEVICE_A)
    _require(occupancy_a.get("status") == "OCCUPIED", "A did not occupy device A")
    _require(occupancy_a.get("owner_task_id") == "t1-devices", "A owner mismatch")
    _require(occupancy_a.get("ref_count") == 1, "A claim count mismatch")
    steps.append("a4-10-a-held")

    b, b_record, _ = await _send(
        nav_client,
        label="b-device-b",
        endpoint=NAVIGATE_UID,
        task_id="t2-devices",
        device_id=DEVICE_B,
        x=10.2,
        y=10.0,
    )
    goals.append(b_record)
    b_outcome = await b.result(timeout=10.0)
    finish_b = _finish_goal_record(b_record, b_outcome)
    _require(finish_b["status"] == "SUCCEEDED", "B did not complete while A was held")
    _require(not a_result.done(), "A finished before B completed")
    occupancy_a = await resources.get_resource(DEVICE_A)
    occupancy_b = await resources.get_resource(DEVICE_B)
    _require(occupancy_a.get("status") == "OCCUPIED", "A lost occupancy while held")
    _require(occupancy_b.get("status") == "FREE", "B did not release its own device")
    steps.append("a4-10-b-completed-while-a-held")

    _release_goal(control_dir, a)
    a_outcome = await a_result
    finish_a = _finish_goal_record(a_record, a_outcome)
    _require(finish_a["status"] == "SUCCEEDED", "A did not complete after release")
    occupancy_a = await resources.get_resource(DEVICE_A)
    _require(occupancy_a.get("status") == "FREE", "A did not release device A")
    steps.append("a4-10-a-completed")
    return {
        "goals": goals,
        "steps": steps,
    }


async def _run_a4_03_fault(
    *,
    control_dir: Path,
    nav_client: _NavigateClient,
    resources: _ResourceClient,
) -> dict[str, object]:
    goal = _goal(
        task_id="fault-acquire",
        device_id=DEVICE_A,
        x=10.3,
        y=5.0,
    )
    handle = await nav_client.send_goal(goal, timeout=3.0)
    _require(handle.accepted, "fault goal was not accepted")
    record = _goal_record(
        label="fault-timeout",
        endpoint=NAVIGATE_UID,
        task_id="fault-acquire",
        device_id=DEVICE_A,
        handle=handle,
    )
    outcome = await handle.result(timeout=10.0)
    _finish_goal_record(record, outcome)
    _require(outcome.status == action_pb2.GOAL_STATUS_ABORTED, "fault goal was not aborted")
    _require(outcome.reason == "CLAIM_UNKNOWN", "fault goal did not report CLAIM_UNKNOWN")
    _require(
        not (control_dir / f"entered-{handle.goal_id}.json").exists(),
        "fault goal reached Mock enqueue after a lost Acquire reply",
    )
    snapshot = await resources.get_resource(DEVICE_A)
    _require(snapshot.get("status") == "FREE", "fault goal left the resource occupied")
    claim_status = await resources.get_claim(
        _claim(device_id=DEVICE_A, task_id="fault-acquire", claim_id=str(handle.goal_id))
    )
    _require(
        claim_status == resource_pb2.GetResponse.STATUS_CLOSED,
        "fault claim was not closed by Withdraw",
    )
    return {
        "goals": [record],
        "final_occupancy": snapshot,
        "claim_status": _status_name(_GET_STATUS, claim_status),
    }


async def _run_a7_05_dual_claims(
    *,
    control_dir: Path,
    nav_client: _NavigateClient,
    alt_client: _NavigateClient,
    resources: _ResourceClient,
) -> dict[str, object]:
    goals: list[dict[str, object]] = []
    ref_counts: list[int] = []
    steps: list[str] = []
    task_id = "t1-a705"

    g1, g1_record, _ = await _send(
        nav_client,
        label="g1",
        endpoint=NAVIGATE_UID,
        task_id=task_id,
        device_id=DEVICE_A,
        x=10.3,
        y=5.0,
    )
    goals.append(g1_record)
    g2, g2_record, _ = await _send(
        alt_client,
        label="g2",
        endpoint=ALT_NAVIGATE_UID,
        task_id=task_id,
        device_id=DEVICE_A,
        x=10.2,
        y=5.0,
    )
    goals.append(g2_record)
    g1_result = asyncio.create_task(g1.result(timeout=10.0))
    g2_result = asyncio.create_task(g2.result(timeout=10.0))
    await _wait_entered(control_dir, g1)
    await _wait_entered(control_dir, g2)
    _require(g1.goal_id != g2.goal_id, "same-task goals reused a UUID")
    g1_claim = _claim(device_id=DEVICE_A, task_id=task_id, claim_id=str(g1.goal_id))
    g2_claim = _claim(device_id=DEVICE_A, task_id=task_id, claim_id=str(g2.goal_id))
    _require(
        await resources.get_claim(g1_claim) == resource_pb2.GetResponse.STATUS_GRANTED,
        "G1 claim was not granted",
    )
    _require(
        await resources.get_claim(g2_claim) == resource_pb2.GetResponse.STATUS_GRANTED,
        "G2 claim was not granted",
    )
    occupancy = await resources.get_resource(DEVICE_A)
    _require(occupancy.get("status") == "OCCUPIED", "dual claims did not occupy the device")
    _require(occupancy.get("owner_task_id") == task_id, "dual-claim owner mismatch")
    _require(occupancy.get("ref_count") == 2, "dual claims were not counted as two")
    ref_counts.append(2)
    steps.append("a7-05-dual-claims-held")

    conflict_claim = _claim(
        device_id=DEVICE_A,
        task_id="t2-a705",
        claim_id=str(uuid4()),
    )
    conflict_status = await resources.acquire(conflict_claim)
    _require(
        conflict_status == resource_pb2.AcquireResponse.STATUS_BUSY,
        "different task was not rejected BUSY",
    )
    _require(
        await resources.get_claim(conflict_claim) == resource_pb2.GetResponse.STATUS_BUSY,
        "conflict decision was not retained",
    )
    occupancy = await resources.get_resource(DEVICE_A)
    _require(occupancy.get("ref_count") == 2, "conflict changed the owner's ref count")
    steps.append("a7-05-conflict-busy")

    cancel_reply = await g1.cancel(timeout=3.0)
    _require(
        cancel_reply.decision == action_pb2.CANCEL_DECISION_ACCEPTED,
        "G1 cancel was not accepted",
    )
    _release_goal(control_dir, g1)
    g1_outcome = await g1_result
    _finish_goal_record(g1_record, g1_outcome)
    _require(g1_outcome.status == action_pb2.GOAL_STATUS_CANCELED, "G1 was not canceled")
    _require(
        await resources.get_claim(g1_claim) == resource_pb2.GetResponse.STATUS_CLOSED,
        "G1 claim remained active after cancel",
    )
    _require(
        await resources.get_claim(g2_claim) == resource_pb2.GetResponse.STATUS_GRANTED,
        "G1 cancel removed G2's claim",
    )
    _require(not g2_result.done(), "G2 completed while its release barrier was held")
    occupancy = await resources.get_resource(DEVICE_A)
    _require(occupancy.get("ref_count") == 1, "G1 release did not leave exactly G2")
    ref_counts.append(1)
    steps.append("a7-05-g1-canceled-g2-active")

    _release_goal(control_dir, g2)
    g2_outcome = await g2_result
    _finish_goal_record(g2_record, g2_outcome)
    _require(g2_outcome.status == action_pb2.GOAL_STATUS_SUCCEEDED, "G2 did not succeed")
    occupancy = await resources.get_resource(DEVICE_A)
    _require(occupancy.get("status") == "FREE", "device did not become FREE after G2")
    ref_counts.append(0)
    steps.append("a7-05-g2-completed-free")

    replay_status = await resources.acquire(conflict_claim)
    _require(
        replay_status == resource_pb2.AcquireResponse.STATUS_BUSY,
        "replayed conflict claim was not retained BUSY",
    )
    new_owner_claim = _claim(
        device_id=DEVICE_A,
        task_id="t2-a705",
        claim_id=str(uuid4()),
    )
    new_acquire_status = await resources.acquire(new_owner_claim)
    _require(
        new_acquire_status == resource_pb2.AcquireResponse.STATUS_GRANTED,
        "new owner claim was not granted",
    )
    _require(
        await resources.get_claim(new_owner_claim) == resource_pb2.GetResponse.STATUS_GRANTED,
        "new owner claim was not GRANTED",
    )
    occupancy = await resources.get_resource(DEVICE_A)
    _require(occupancy.get("owner_task_id") == "t2-a705", "new owner task mismatch")
    _require(occupancy.get("ref_count") == 1, "new owner ref count mismatch")
    ref_counts.append(1)
    steps.append("a7-05-new-owner-granted")

    late_release_status = await resources.release(g1_claim)
    _require(
        late_release_status == resource_pb2.ReleaseResponse.STATUS_RELEASED,
        "late G1 release did not return the retained idempotent result",
    )
    _require(
        await resources.get_claim(new_owner_claim) == resource_pb2.GetResponse.STATUS_GRANTED,
        "late G1 release damaged the new owner claim",
    )
    occupancy = await resources.get_resource(DEVICE_A)
    _require(occupancy.get("owner_task_id") == "t2-a705", "late release changed the new owner")
    _require(occupancy.get("ref_count") == 1, "late release changed the new owner ref count")
    ref_counts.append(1)
    steps.append("a7-05-late-g1-release-preserved-owner")

    new_release_status = await resources.release(new_owner_claim)
    _require(
        new_release_status == resource_pb2.ReleaseResponse.STATUS_RELEASED,
        "new owner claim was not released",
    )
    occupancy = await resources.get_resource(DEVICE_A)
    _require(occupancy.get("status") == "FREE", "new owner release did not leave FREE")
    ref_counts.append(0)
    steps.append("a7-05-new-owner-released")

    return {
        "goals": goals,
        "ref_counts": ref_counts,
        "steps": steps,
        "g2_active_after_g1_cancel": True,
        "conflict": {
            "task_id": conflict_claim.task_id,
            "claim_id": conflict_claim.claim_id,
            "first_status": _status_name(_ACQUIRE_STATUS, conflict_status),
            "replay_status": _status_name(_ACQUIRE_STATUS, replay_status),
        },
        "new_owner": {
            "task_id": new_owner_claim.task_id,
            "claim_id": new_owner_claim.claim_id,
            "acquire_status": _status_name(_ACQUIRE_STATUS, new_acquire_status),
            "release_status": _status_name(_RELEASE_STATUS, new_release_status),
        },
        "late_g1_release_status": _status_name(_RELEASE_STATUS, late_release_status),
    }


async def _wait_components_ready(
    nav_client: _NavigateClient,
    alt_client: _NavigateClient,
    resources: _ResourceClient,
) -> None:
    await _wait_until(
        lambda: nav_client.is_matching and alt_client.is_matching and resources.is_matching
    )


async def _run(endpoint: str, scenario: Scenario, control_dir: Path) -> dict[str, object]:
    session = await open_session(_client_config(endpoint))
    result: dict[str, object] = {
        "pid": os.getpid(),
        "role": "client",
        "scenario": scenario,
        "site_id": SITE_ID,
        "versions": {
            "command-platform-common-contracts": version("command-platform-common-contracts"),
            "command-platform-device-contracts": version("command-platform-device-contracts"),
            "command-platform-device-manager": version("command-platform-device-manager"),
            "command-platform-mock-adapter": version("command-platform-mock-adapter"),
            "command-platform-resource-contracts": version("command-platform-resource-contracts"),
            "command-platform-resource-manager": version("command-platform-resource-manager"),
            "command-platform-sdk": version("command-platform-sdk"),
        },
    }
    try:
        async with Node("p4-04-client", session) as node:
            nav_client: _NavigateClient = node.create_action_client(NAVIGATE_UID, NAVIGATE_SPEC)
            alt_client: _NavigateClient = node.create_action_client(
                ALT_NAVIGATE_UID,
                NAVIGATE_SPEC,
            )
            resources = _ResourceClient(node)
            await _wait_components_ready(nav_client, alt_client, resources)
            if scenario == "a4_09_a4_10":
                result["a4_09"] = await _run_a4_09(
                    control_dir=control_dir,
                    session=session,
                    nav_client=nav_client,
                    alt_client=alt_client,
                    resources=resources,
                )
                result["a4_10"] = await _run_a4_10(
                    control_dir=control_dir,
                    nav_client=nav_client,
                    resources=resources,
                )
            elif scenario == "a4_03_fault":
                result["a4_03_fault"] = await _run_a4_03_fault(
                    control_dir=control_dir,
                    nav_client=nav_client,
                    resources=resources,
                )
            else:
                result["a7_05"] = await _run_a7_05_dual_claims(
                    control_dir=control_dir,
                    nav_client=nav_client,
                    alt_client=alt_client,
                    resources=resources,
                )
    finally:
        if not session.is_closed():  # pyright: ignore[reportUnknownMemberType]
            session.close()  # pyright: ignore[reportUnknownMemberType]
    return result


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument(
        "--scenario",
        choices=("a4_09_a4_10", "a4_03_fault", "a7_05_dual_claims"),
        default="a4_09_a4_10",
    )
    parser.add_argument("--control-dir", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    return parser.parse_args()


def main() -> None:
    """Run one isolated client scenario and write its sanitized report."""
    args = _parse_args()
    endpoint = str(args.endpoint)
    scenario = cast(Scenario, args.scenario)
    control_dir = cast(Path, args.control_dir)
    report_path = cast(Path, args.report)
    control_dir.mkdir(parents=True, exist_ok=True)
    report = asyncio.run(_run(endpoint, scenario, control_dir))
    _atomic_write_json(report_path, report)


if __name__ == "__main__":
    main()
