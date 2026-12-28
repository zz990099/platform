"""Test-only Resource Manager server and client workers for cross-process acceptance."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import zenoh

from command_platform.resources.v1 import resource_pb2
from command_platform_contracts.resources.v1.bindings import RESOURCE_SERVICE_BINDINGS
from command_platform_sdk import Node, ServiceClient, ServiceTimeoutError, open_session
from resource_manager import MemoryResourceStore, ResourceManagerConfig, ResourceManagerRuntime

LOST_REQUEST_RESOURCE = "UAV-LOST-REQUEST"
LOST_REPLY_RESOURCE = "UAV-LOST-REPLY"
LOST_REQUEST_CLAIM = "61111111-1111-4111-8111-111111111111"
LOST_REPLY_CLAIM_TARGET = "62222222-2222-4222-8222-222222222222"
LOST_REPLY_NEW_CLAIM = "63333333-3333-4333-8333-333333333333"

LOST_ACQUIRE_RESOURCE = "UAV-LOST-ACQUIRE"
LOST_ACQUIRE_OTHER_RESOURCE = "UAV-OTHER"
LOST_ACQUIRE_CLAIM_PARENT = "71111111-1111-4111-8111-111111111111"
LOST_ACQUIRE_CLAIM_TARGET = "72222222-2222-4222-8222-222222222222"
LOST_ACQUIRE_CLAIM_OTHER = "73333333-3333-4333-8333-333333333333"

_ACQUIRE_STATUS: dict[int, str] = {
    int(resource_pb2.AcquireResponse.STATUS_GRANTED): "GRANTED",
    int(resource_pb2.AcquireResponse.STATUS_BUSY): "BUSY",
    int(resource_pb2.AcquireResponse.STATUS_CLOSED): "CLOSED",
}
_RELEASE_STATUS: dict[int, str] = {
    int(resource_pb2.ReleaseResponse.STATUS_RELEASED): "RELEASED",
    int(resource_pb2.ReleaseResponse.STATUS_MISMATCH): "MISMATCH",
}
_WITHDRAW_STATUS: dict[int, str] = {
    int(resource_pb2.WithdrawResponse.STATUS_CLOSED): "CLOSED",
}
_GET_STATUS: dict[int, str] = {
    int(resource_pb2.GetResponse.STATUS_FREE): "FREE",
    int(resource_pb2.GetResponse.STATUS_OCCUPIED): "OCCUPIED",
    int(resource_pb2.GetResponse.STATUS_GRANTED): "GRANTED",
    int(resource_pb2.GetResponse.STATUS_BUSY): "BUSY",
    int(resource_pb2.GetResponse.STATUS_CLOSED): "CLOSED",
    int(resource_pb2.GetResponse.STATUS_NOT_FOUND): "NOT_FOUND",
}


def _acquire_name(status: int) -> str:
    return _ACQUIRE_STATUS.get(status, f"UNKNOWN_{status}")


def _release_name(status: int) -> str:
    return _RELEASE_STATUS.get(status, f"UNKNOWN_{status}")


def _withdraw_name(status: int) -> str:
    return _WITHDRAW_STATUS.get(status, f"UNKNOWN_{status}")


def _get_name(status: int) -> str:
    return _GET_STATUS.get(status, f"UNKNOWN_{status}")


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
        raise AssertionError("worker report contains a private-key marker")
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(rendered, encoding="utf-8")
    temporary.replace(path)


def _claim(
    *,
    site_id: str,
    resource_id: str,
    task_id: str,
    claim_id: str,
) -> resource_pb2.Claim:
    return resource_pb2.Claim(
        resource=resource_pb2.ResourceKey(site_id=site_id, resource_id=resource_id),
        task_id=task_id,
        claim_id=claim_id,
    )


def _summary_payload(response: resource_pb2.GetResponse) -> dict[str, object]:
    return {
        "status": _get_name(response.status),
        "owner_task_id": response.owner_task_id if response.HasField("owner_task_id") else None,
        "ref_count": response.ref_count if response.HasField("ref_count") else None,
    }


async def _wait_file(path: Path, timeout: float = 20.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not path.is_file():
        if loop.time() >= deadline:
            raise RuntimeError(f"timed out waiting for barrier file {path.name}")
        await asyncio.sleep(0.02)


async def _wait_until(predicate: Callable[[], bool], timeout: float = 3.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met within timeout")
        await asyncio.sleep(0.01)


class _FaultStore(MemoryResourceStore):
    """Test-only store that drops one selected reply after committing its state change."""

    def __init__(
        self,
        *,
        site_id: str,
        retention_s: float,
        drop_acquire_claim: str | None,
        drop_release_claim: str | None,
    ) -> None:
        super().__init__(site_id=site_id, retention_s=retention_s)
        self._drop_acquire_claim = drop_acquire_claim
        self._drop_release_claim = drop_release_claim
        self.dropped_reply_count = 0

    def acquire(self, claim: resource_pb2.Claim) -> resource_pb2.AcquireResponse:
        response = super().acquire(claim)
        if claim.claim_id == self._drop_acquire_claim:
            self._drop_acquire_claim = None
            self.dropped_reply_count += 1
            raise asyncio.CancelledError
        return response

    def release(self, claim: resource_pb2.Claim) -> resource_pb2.ReleaseResponse:
        response = super().release(claim)
        if claim.claim_id == self._drop_release_claim:
            self._drop_release_claim = None
            self.dropped_reply_count += 1
            raise asyncio.CancelledError
        return response


def _active_rows(store: MemoryResourceStore) -> list[dict[str, object]]:
    return [
        {
            "site_id": row.site_id,
            "resource_id": row.resource_id,
            "owner_task_id": row.owner_task_id,
            "claim_ids": sorted(row.claim_ids),
            "ref_count": row.ref_count,
        }
        for row in sorted(
            store.active_snapshot(),
            key=lambda item: (item.site_id, item.resource_id),
        )
    ]


def _recent_rows(store: MemoryResourceStore) -> list[dict[str, object]]:
    return [
        {
            "site_id": row.site_id,
            "resource_id": row.resource_id,
            "task_id": row.task_id,
            "claim_id": row.claim_id,
            "decision": row.decision.value,
            "expires_at": row.expires_at,
        }
        for row in sorted(
            store.recent_snapshot(),
            key=lambda item: (item.site_id, item.resource_id, item.task_id, item.claim_id),
        )
    ]


async def _run_server(
    *,
    endpoint: str,
    site_id: str,
    retention_s: float,
    control_dir: Path,
    report_path: Path,
    ready_file: Path | None,
    drop_acquire_claim: str | None,
    drop_release_claim: str | None,
) -> None:
    config = ResourceManagerConfig(
        site_id=site_id,
        retention_s=retention_s,
        router_endpoint=endpoint,
    )
    store = _FaultStore(
        site_id=site_id,
        retention_s=retention_s,
        drop_acquire_claim=drop_acquire_claim,
        drop_release_claim=drop_release_claim,
    )
    session = await open_session(_client_config(endpoint))
    runtime: ResourceManagerRuntime | None = None
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed: list[signal.Signals] = []
    try:
        runtime = await ResourceManagerRuntime.start(config, session=session, store=store)
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
            installed.append(sig)
        ready_path = ready_file if ready_file is not None else control_dir / "server_ready"
        _atomic_write_json(
            ready_path,
            {
                "pid": os.getpid(),
                "role": "server",
                "site_id": site_id,
                "services": list(runtime.handler_entries),
            },
        )
        await stop.wait()

        entries = runtime.handler_entries
        active = _active_rows(store)
        recent = _recent_rows(store)
        dropped = store.dropped_reply_count
        await runtime.close()
        runtime_closed = runtime.is_closed
        session_open_after_runtime = not session.is_closed()  # pyright: ignore[reportUnknownMemberType]
        session.close()  # pyright: ignore[reportUnknownMemberType]
        session_closed = session.is_closed()  # pyright: ignore[reportUnknownMemberType]
        _atomic_write_json(
            report_path,
            {
                "pid": os.getpid(),
                "role": "server",
                "handler_entries": entries,
                "active": active,
                "recent": recent,
                "dropped_reply_count": dropped,
                "runtime_closed": runtime_closed,
                "session_open_after_runtime": session_open_after_runtime,
                "session_closed": session_closed,
            },
        )
    finally:
        for sig in installed:
            loop.remove_signal_handler(sig)
        if runtime is not None:
            await runtime.close()
        if not session.is_closed():  # pyright: ignore[reportUnknownMemberType]
            session.close()  # pyright: ignore[reportUnknownMemberType]


@dataclass(slots=True)
class _ServiceClients:
    acquire: ServiceClient[resource_pb2.AcquireRequest, resource_pb2.AcquireResponse]
    release: ServiceClient[resource_pb2.ReleaseRequest, resource_pb2.ReleaseResponse]
    withdraw: ServiceClient[resource_pb2.WithdrawRequest, resource_pb2.WithdrawResponse]
    get: ServiceClient[resource_pb2.GetRequest, resource_pb2.GetResponse]
    get_claim: ServiceClient[resource_pb2.GetRequest, resource_pb2.GetResponse]

    @property
    def all_matching(self) -> bool:
        return (
            self.acquire.is_matching
            and self.release.is_matching
            and self.withdraw.is_matching
            and self.get.is_matching
            and self.get_claim.is_matching
        )


def _create_clients(node: Node) -> _ServiceClients:
    bindings = RESOURCE_SERVICE_BINDINGS
    return _ServiceClients(
        acquire=node.create_client(bindings.acquire.uid, bindings.acquire.spec),
        release=node.create_client(bindings.release.uid, bindings.release.spec),
        withdraw=node.create_client(bindings.withdraw.uid, bindings.withdraw.spec),
        get=node.create_client(bindings.get.uid, bindings.get.spec),
        get_claim=node.create_client(bindings.get_claim.uid, bindings.get_claim.spec),
    )


async def _run_compete(
    *,
    endpoint: str,
    site_id: str,
    control_dir: Path,
    report_path: Path,
    client_role: str,
    shared_claim: str,
    own_claim: str,
) -> None:
    shared_resource = "UAV-SHARED"
    own_resource = f"UAV-{client_role.upper()}"
    task_id = f"task-{client_role}"
    session = await open_session(_client_config(endpoint))
    try:
        async with Node(f"resource-{client_role}-{os.getpid()}", session) as node:
            clients = _create_clients(node)
            await _wait_until(lambda: clients.all_matching)
            _atomic_write_json(
                control_dir / f"{client_role}_ready",
                {"pid": os.getpid(), "role": client_role},
            )
            await _wait_file(control_dir / "go")

            shared_response = await clients.acquire.call(
                resource_pb2.AcquireRequest(
                    claim=_claim(
                        site_id=site_id,
                        resource_id=shared_resource,
                        task_id=task_id,
                        claim_id=shared_claim,
                    )
                ),
                timeout=2.0,
            )
            own_response = await clients.acquire.call(
                resource_pb2.AcquireRequest(
                    claim=_claim(
                        site_id=site_id,
                        resource_id=own_resource,
                        task_id=task_id,
                        claim_id=own_claim,
                    )
                ),
                timeout=2.0,
            )
            summary = await clients.get.call(
                resource_pb2.GetRequest(
                    resource=resource_pb2.ResourceKey(
                        site_id=site_id,
                        resource_id=shared_resource,
                    )
                ),
                timeout=2.0,
            )
            _atomic_write_json(
                report_path,
                {
                    "pid": os.getpid(),
                    "role": client_role,
                    "task_id": task_id,
                    "shared_status": _acquire_name(shared_response.status),
                    "own_status": _acquire_name(own_response.status),
                    "shared_summary": _summary_payload(summary),
                },
            )
    finally:
        session.close()  # pyright: ignore[reportUnknownMemberType]


async def _run_release_loss(
    *,
    endpoint: str,
    site_id: str,
    report_path: Path,
) -> None:
    session = await open_session(_client_config(endpoint))
    try:
        async with Node(f"resource-release-loss-{os.getpid()}", session) as node:
            clients = _create_clients(node)
            await _wait_until(lambda: clients.all_matching)

            lost_request = _claim(
                site_id=site_id,
                resource_id=LOST_REQUEST_RESOURCE,
                task_id="task-t1",
                claim_id=LOST_REQUEST_CLAIM,
            )
            lost_reply = _claim(
                site_id=site_id,
                resource_id=LOST_REPLY_RESOURCE,
                task_id="task-t1",
                claim_id=LOST_REPLY_CLAIM_TARGET,
            )
            new_owner = _claim(
                site_id=site_id,
                resource_id=LOST_REPLY_RESOURCE,
                task_id="task-t2",
                claim_id=LOST_REPLY_NEW_CLAIM,
            )

            lost_request_acquire = await clients.acquire.call(
                resource_pb2.AcquireRequest(claim=lost_request),
                timeout=2.0,
            )
            lost_request_before = await clients.get_claim.call(
                resource_pb2.GetRequest(claim=lost_request),
                timeout=2.0,
            )
            lost_request_release = await clients.release.call(
                resource_pb2.ReleaseRequest(claim=lost_request),
                timeout=2.0,
            )
            lost_request_after = await clients.get_claim.call(
                resource_pb2.GetRequest(claim=lost_request),
                timeout=2.0,
            )

            lost_reply_acquire = await clients.acquire.call(
                resource_pb2.AcquireRequest(claim=lost_reply),
                timeout=2.0,
            )
            release_error = "NONE"
            release_result_unknown = False
            try:
                await clients.release.call(
                    resource_pb2.ReleaseRequest(claim=lost_reply),
                    timeout=0.5,
                )
            except ServiceTimeoutError as exc:
                release_error = type(exc).__name__
                release_result_unknown = bool(exc.result_unknown)
            lost_reply_after = await clients.get_claim.call(
                resource_pb2.GetRequest(claim=lost_reply),
                timeout=2.0,
            )
            new_owner_acquire = await clients.acquire.call(
                resource_pb2.AcquireRequest(claim=new_owner),
                timeout=2.0,
            )
            new_owner_summary = await clients.get.call(
                resource_pb2.GetRequest(resource=new_owner.resource),
                timeout=2.0,
            )
            new_owner_claim = await clients.get_claim.call(
                resource_pb2.GetRequest(claim=new_owner),
                timeout=2.0,
            )
            _atomic_write_json(
                report_path,
                {
                    "pid": os.getpid(),
                    "role": "release-loss",
                    "lost_request_acquire": _acquire_name(lost_request_acquire.status),
                    "lost_request_get_claim_before": _get_name(lost_request_before.status),
                    "lost_request_release": _release_name(lost_request_release.status),
                    "lost_request_get_claim_after": _get_name(lost_request_after.status),
                    "lost_reply_acquire": _acquire_name(lost_reply_acquire.status),
                    "lost_reply_error": release_error,
                    "lost_reply_result_unknown": release_result_unknown,
                    "lost_reply_get_claim": _get_name(lost_reply_after.status),
                    "new_owner_acquire": _acquire_name(new_owner_acquire.status),
                    "new_owner_summary": _summary_payload(new_owner_summary),
                    "new_owner_get_claim": _get_name(new_owner_claim.status),
                },
            )
    finally:
        session.close()  # pyright: ignore[reportUnknownMemberType]


async def _run_withdraw_after_lost_acquire(
    *,
    endpoint: str,
    site_id: str,
    report_path: Path,
) -> None:
    session = await open_session(_client_config(endpoint))
    try:
        async with Node(f"resource-withdraw-loss-{os.getpid()}", session) as node:
            clients = _create_clients(node)
            await _wait_until(lambda: clients.all_matching)

            parent = _claim(
                site_id=site_id,
                resource_id=LOST_ACQUIRE_RESOURCE,
                task_id="task-t1",
                claim_id=LOST_ACQUIRE_CLAIM_PARENT,
            )
            lost_child = _claim(
                site_id=site_id,
                resource_id=LOST_ACQUIRE_RESOURCE,
                task_id="task-t1",
                claim_id=LOST_ACQUIRE_CLAIM_TARGET,
            )
            other = _claim(
                site_id=site_id,
                resource_id=LOST_ACQUIRE_OTHER_RESOURCE,
                task_id="task-t1",
                claim_id=LOST_ACQUIRE_CLAIM_OTHER,
            )

            parent_acquire = await clients.acquire.call(
                resource_pb2.AcquireRequest(claim=parent),
                timeout=2.0,
            )
            child_acquire_error = "NONE"
            child_acquire_result_unknown = False
            try:
                await clients.acquire.call(
                    resource_pb2.AcquireRequest(claim=lost_child),
                    timeout=0.5,
                )
            except ServiceTimeoutError as exc:
                child_acquire_error = type(exc).__name__
                child_acquire_result_unknown = bool(exc.result_unknown)
            child_withdraw = await clients.withdraw.call(
                resource_pb2.WithdrawRequest(claim=lost_child),
                timeout=2.0,
            )
            child_claim = await clients.get_claim.call(
                resource_pb2.GetRequest(claim=lost_child),
                timeout=2.0,
            )
            parent_summary = await clients.get.call(
                resource_pb2.GetRequest(resource=parent.resource),
                timeout=2.0,
            )
            parent_claim = await clients.get_claim.call(
                resource_pb2.GetRequest(claim=parent),
                timeout=2.0,
            )

            other_acquire = await clients.acquire.call(
                resource_pb2.AcquireRequest(claim=other),
                timeout=2.0,
            )
            other_release = await clients.release.call(
                resource_pb2.ReleaseRequest(claim=other),
                timeout=2.0,
            )
            other_summary = await clients.get.call(
                resource_pb2.GetRequest(resource=other.resource),
                timeout=2.0,
            )
            _atomic_write_json(
                report_path,
                {
                    "pid": os.getpid(),
                    "role": "withdraw-after-lost-acquire",
                    "parent_acquire": _acquire_name(parent_acquire.status),
                    "child_acquire_error": child_acquire_error,
                    "child_acquire_result_unknown": child_acquire_result_unknown,
                    "child_withdraw": _withdraw_name(child_withdraw.status),
                    "child_get_claim": _get_name(child_claim.status),
                    "parent_get": _summary_payload(parent_summary),
                    "parent_get_claim": _get_name(parent_claim.status),
                    "other_acquire": _acquire_name(other_acquire.status),
                    "other_release": _release_name(other_release.status),
                    "other_get": _summary_payload(other_summary),
                    "endpoints_used": [
                        RESOURCE_SERVICE_BINDINGS.acquire.uid,
                        RESOURCE_SERVICE_BINDINGS.release.uid,
                        RESOURCE_SERVICE_BINDINGS.withdraw.uid,
                        RESOURCE_SERVICE_BINDINGS.get.uid,
                        RESOURCE_SERVICE_BINDINGS.get_claim.uid,
                    ],
                },
            )
    finally:
        session.close()  # pyright: ignore[reportUnknownMemberType]


def parse_args() -> argparse.Namespace:
    """Parse worker arguments."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--role",
        choices=("server", "compete", "release-loss", "withdraw-after-lost-acquire"),
        required=True,
    )
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--site-id", default="site-a")
    parser.add_argument("--retention-s", type=float, default=60.0)
    parser.add_argument("--control-dir", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--ready-file", type=Path, default=None)
    parser.add_argument("--drop-acquire-claim", default=None)
    parser.add_argument("--drop-release-claim", default=None)
    parser.add_argument("--client-role", choices=("client-a", "client-b"), default="client-a")
    parser.add_argument("--shared-claim", default="")
    parser.add_argument("--own-claim", default="")
    return parser.parse_args()


def main() -> int:
    """Dispatch one worker role to completion."""
    args = parse_args()
    role: str = args.role
    endpoint: str = args.endpoint
    site_id: str = args.site_id
    retention_s: float = args.retention_s
    control_dir: Path = args.control_dir
    report: Path = args.report
    ready_file: Path | None = args.ready_file
    drop_acquire_claim: str | None = args.drop_acquire_claim
    drop_release_claim: str | None = args.drop_release_claim
    client_role: str = args.client_role
    shared_claim: str = args.shared_claim
    own_claim: str = args.own_claim

    if role == "server":
        asyncio.run(
            _run_server(
                endpoint=endpoint,
                site_id=site_id,
                retention_s=retention_s,
                control_dir=control_dir,
                report_path=report,
                ready_file=ready_file,
                drop_acquire_claim=drop_acquire_claim,
                drop_release_claim=drop_release_claim,
            )
        )
    elif role == "compete":
        asyncio.run(
            _run_compete(
                endpoint=endpoint,
                site_id=site_id,
                control_dir=control_dir,
                report_path=report,
                client_role=client_role,
                shared_claim=shared_claim,
                own_claim=own_claim,
            )
        )
    elif role == "release-loss":
        asyncio.run(
            _run_release_loss(
                endpoint=endpoint,
                site_id=site_id,
                report_path=report,
            )
        )
    else:
        asyncio.run(
            _run_withdraw_after_lost_acquire(
                endpoint=endpoint,
                site_id=site_id,
                report_path=report,
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
