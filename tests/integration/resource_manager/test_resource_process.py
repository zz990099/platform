"""A3-10 to A3-12 independent-process acceptance for Resource Manager."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO, cast

import pytest
import zenoh

from command_platform.resources.v1 import resource_pb2
from command_platform_contracts.resources.v1.bindings import RESOURCE_SERVICE_BINDINGS
from command_platform_sdk import Node, ServiceUnavailableError, open_session
from tests.support.resource_manager_worker import (
    LOST_ACQUIRE_CLAIM_OTHER,
    LOST_ACQUIRE_CLAIM_PARENT,
    LOST_ACQUIRE_CLAIM_TARGET,
    LOST_ACQUIRE_OTHER_RESOURCE,
    LOST_ACQUIRE_RESOURCE,
    LOST_REPLY_CLAIM_TARGET,
    LOST_REPLY_NEW_CLAIM,
    LOST_REPLY_RESOURCE,
    LOST_REQUEST_CLAIM,
    LOST_REQUEST_RESOURCE,
)
from tests.support.router import RouterEndpoint

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[3]
WORKER = ROOT / "tests" / "support" / "resource_manager_worker.py"

SHARED_CLAIM_A = "81111111-1111-4111-8111-111111111111"
SHARED_CLAIM_B = "82222222-2222-4222-8222-222222222222"
OWN_CLAIM_A = "83333333-3333-4333-8333-333333333333"
OWN_CLAIM_B = "84444444-4444-4444-8444-444444444444"


def _read_log(path: Path) -> str:
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8", errors="replace")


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


def _start_command(
    command: list[str],
    *,
    log_path: Path,
) -> tuple[subprocess.Popen[bytes], BinaryIO]:
    log_handle = log_path.open("wb")
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    try:
        process = subprocess.Popen(
            command,
            cwd=ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
    except BaseException:
        log_handle.close()
        raise
    return process, log_handle


def _start_worker(
    arguments: list[str],
    *,
    log_path: Path,
) -> tuple[subprocess.Popen[bytes], BinaryIO]:
    return _start_command(
        [sys.executable, str(WORKER), *arguments],
        log_path=log_path,
    )


def _wait_for_file(
    path: Path,
    *,
    process: subprocess.Popen[bytes],
    log_path: Path,
    timeout_s: float = 20.0,
) -> None:
    deadline = time.monotonic() + timeout_s
    while not path.is_file():
        if process.poll() is not None:
            raise RuntimeError(
                f"process exited early with status {process.returncode}:\n{_read_log(log_path)}"
            )
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"did not publish {path.name} within {timeout_s}s:\n{_read_log(log_path)}"
            )
        time.sleep(0.02)


def _wait_process(
    name: str,
    process: subprocess.Popen[bytes],
    *,
    log_path: Path,
    timeout_s: float = 30.0,
) -> None:
    try:
        process.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5.0)
        raise RuntimeError(
            f"{name} process did not exit within {timeout_s}s:\n{_read_log(log_path)}"
        ) from None
    if process.returncode != 0:
        raise RuntimeError(
            f"{name} process exited with status {process.returncode}:\n{_read_log(log_path)}"
        )


def _stop_process(
    process: subprocess.Popen[bytes] | None,
    *,
    name: str,
    log_path: Path,
    timeout_s: float = 10.0,
    require_success: bool = True,
) -> None:
    if process is None:
        return
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5.0)
            raise RuntimeError(f"{name} did not stop gracefully:\n{_read_log(log_path)}") from None
    if require_success and process.returncode != 0:
        raise RuntimeError(
            f"{name} exited with status {process.returncode}:\n{_read_log(log_path)}"
        )


def _load_report(path: Path) -> dict[str, object]:
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise AssertionError(f"report {path.name} is not a JSON object")
    return cast(dict[str, object], raw)


def _list_of_mappings(value: object, *, label: str) -> list[dict[str, object]]:
    if not isinstance(value, list):
        raise AssertionError(f"{label} is not a list")
    result: list[dict[str, object]] = []
    for item in cast(list[object], value):
        if not isinstance(item, dict):
            raise AssertionError(f"{label} contains a non-object item")
        result.append(cast(dict[str, object], item))
    return result


async def _wait_until(predicate: Callable[[], bool], timeout: float = 3.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not met within timeout")
        await asyncio.sleep(0.01)


async def _assert_no_residual_service(endpoint: str, *, resource_id: str) -> None:
    session = await open_session(_client_config(endpoint))
    try:
        async with Node(f"residual-probe-{os.getpid()}", session) as node:
            bindings = RESOURCE_SERVICE_BINDINGS
            client = node.create_client(bindings.get.uid, bindings.get.spec)
            await _wait_until(lambda: not client.is_matching)
            with pytest.raises(ServiceUnavailableError):
                await client.call(
                    resource_pb2.GetRequest(
                        resource=resource_pb2.ResourceKey(
                            site_id="site-a",
                            resource_id=resource_id,
                        )
                    ),
                    timeout=1.0,
                )
    finally:
        session.close()  # pyright: ignore[reportUnknownMemberType]


async def _wait_service_matching(endpoint: str) -> None:
    session = await open_session(_client_config(endpoint))
    try:
        async with Node(f"matching-probe-{os.getpid()}", session) as node:
            bindings = RESOURCE_SERVICE_BINDINGS
            client = node.create_client(bindings.get.uid, bindings.get.spec)
            await _wait_until(lambda: client.is_matching)
    finally:
        session.close()  # pyright: ignore[reportUnknownMemberType]


@pytest.mark.asyncio
async def test_production_cli_without_ready_file_still_shuts_down_cleanly(
    isolated_router: RouterEndpoint,
    tmp_path: Path,
) -> None:
    """The production CLI starts without a ready file and exits cleanly on SIGTERM."""
    config_path = tmp_path / "resource.yaml"
    config_path.write_text(
        f"site_id: site-a\nretention_s: 60\nrouter:\n  endpoint: {isolated_router.endpoint}\n",
        encoding="utf-8",
    )
    server_log = tmp_path / "server.log"
    server_process: subprocess.Popen[bytes] | None = None
    server_handle: BinaryIO | None = None
    try:
        server_process, server_handle = _start_command(
            [
                sys.executable,
                "-m",
                "resource_manager",
                "--config",
                str(config_path),
            ],
            log_path=server_log,
        )
        await _wait_service_matching(isolated_router.endpoint)
        _stop_process(
            server_process,
            name="production resource-manager",
            log_path=server_log,
        )
        server_process = None
        await _assert_no_residual_service(
            isolated_router.endpoint,
            resource_id="UAV-NO-READY-FILE",
        )
    finally:
        try:
            _stop_process(
                server_process,
                name="production resource-manager",
                log_path=server_log,
                require_success=False,
            )
        finally:
            if server_handle is not None:
                server_handle.close()


@pytest.mark.asyncio
async def test_a310_two_process_competition_and_production_cli(
    isolated_router: RouterEndpoint,
    tmp_path: Path,
) -> None:
    """A3-10: two client processes race; one wins shared resource, both win own resource."""
    control_dir = tmp_path / "control"
    control_dir.mkdir()
    server_process: subprocess.Popen[bytes] | None = None
    server_handle: BinaryIO | None = None
    client_a: subprocess.Popen[bytes] | None = None
    client_a_handle: BinaryIO | None = None
    client_b: subprocess.Popen[bytes] | None = None
    client_b_handle: BinaryIO | None = None
    server_log = tmp_path / "server.log"
    client_a_log = tmp_path / "client_a.log"
    client_b_log = tmp_path / "client_b.log"
    try:
        config_path = tmp_path / "resource.yaml"
        config_path.write_text(
            f"site_id: site-a\nretention_s: 60\nrouter:\n  endpoint: {isolated_router.endpoint}\n",
            encoding="utf-8",
        )
        ready_file = control_dir / "production_ready.json"
        server_process, server_handle = _start_command(
            [
                sys.executable,
                "-m",
                "resource_manager",
                "--config",
                str(config_path),
                "--ready-file",
                str(ready_file),
            ],
            log_path=server_log,
        )
        _wait_for_file(
            ready_file,
            process=server_process,
            log_path=server_log,
        )
        ready = _load_report(ready_file)
        assert ready["pid"] == server_process.pid
        assert ready["site_id"] == "site-a"
        assert ready["router_endpoint"] == isolated_router.endpoint
        bindings = RESOURCE_SERVICE_BINDINGS
        assert set(cast(list[str], ready["services"])) == {
            bindings.acquire.uid,
            bindings.release.uid,
            bindings.withdraw.uid,
            bindings.get.uid,
            bindings.get_claim.uid,
        }

        common = [
            "--endpoint",
            isolated_router.endpoint,
            "--site-id",
            "site-a",
            "--control-dir",
            str(control_dir),
        ]
        client_a, client_a_handle = _start_worker(
            [
                "--role",
                "compete",
                *common,
                "--report",
                str(control_dir / "client_a.json"),
                "--client-role",
                "client-a",
                "--shared-claim",
                SHARED_CLAIM_A,
                "--own-claim",
                OWN_CLAIM_A,
            ],
            log_path=client_a_log,
        )
        client_b, client_b_handle = _start_worker(
            [
                "--role",
                "compete",
                *common,
                "--report",
                str(control_dir / "client_b.json"),
                "--client-role",
                "client-b",
                "--shared-claim",
                SHARED_CLAIM_B,
                "--own-claim",
                OWN_CLAIM_B,
            ],
            log_path=client_b_log,
        )
        _wait_for_file(
            control_dir / "client-a_ready",
            process=client_a,
            log_path=client_a_log,
        )
        _wait_for_file(
            control_dir / "client-b_ready",
            process=client_b,
            log_path=client_b_log,
        )
        (control_dir / "go").write_text("go\n", encoding="utf-8")
        _wait_process("client-a", client_a, log_path=client_a_log)
        _wait_process("client-b", client_b, log_path=client_b_log)

        report_a = _load_report(control_dir / "client_a.json")
        report_b = _load_report(control_dir / "client_b.json")
        assert (
            len(
                {
                    server_process.pid,
                    cast(int, report_a["pid"]),
                    cast(int, report_b["pid"]),
                }
            )
            == 3
        )
        shared_statuses = {
            cast(str, report_a["shared_status"]),
            cast(str, report_b["shared_status"]),
        }
        assert shared_statuses == {"GRANTED", "BUSY"}
        winner = report_a if report_a["shared_status"] == "GRANTED" else report_b
        winner_task = cast(str, winner["task_id"])
        expected_summary = {
            "status": "OCCUPIED",
            "owner_task_id": winner_task,
            "ref_count": 1,
        }
        assert report_a["shared_summary"] == expected_summary
        assert report_b["shared_summary"] == expected_summary
        assert report_a["own_status"] == "GRANTED"
        assert report_b["own_status"] == "GRANTED"

        _stop_process(
            server_process,
            name="production resource-manager",
            log_path=server_log,
        )
        server_process = None
        await _assert_no_residual_service(
            isolated_router.endpoint,
            resource_id="UAV-SHARED",
        )
    finally:
        for label, process, handle, log_path in (
            ("client-a", client_a, client_a_handle, client_a_log),
            ("client-b", client_b, client_b_handle, client_b_log),
        ):
            try:
                _stop_process(
                    process,
                    name=label,
                    log_path=log_path,
                    require_success=False,
                )
            finally:
                if handle is not None:
                    handle.close()
        try:
            _stop_process(
                server_process,
                name="production resource-manager",
                log_path=server_log,
                require_success=False,
            )
        finally:
            if server_handle is not None:
                server_handle.close()


@pytest.mark.asyncio
async def test_a311_lost_release_request_and_reply(
    isolated_router: RouterEndpoint,
    tmp_path: Path,
) -> None:
    """A3-11: a lost request leaves the claim GRANTED; a lost reply leaves it CLOSED."""
    control_dir = tmp_path / "control"
    control_dir.mkdir()
    server_log = tmp_path / "server.log"
    client_log = tmp_path / "client.log"
    server_process: subprocess.Popen[bytes] | None = None
    server_handle: BinaryIO | None = None
    client_process: subprocess.Popen[bytes] | None = None
    client_handle: BinaryIO | None = None
    try:
        server_process, server_handle = _start_worker(
            [
                "--role",
                "server",
                "--endpoint",
                isolated_router.endpoint,
                "--site-id",
                "site-a",
                "--retention-s",
                "60",
                "--control-dir",
                str(control_dir),
                "--report",
                str(control_dir / "server.json"),
                "--ready-file",
                str(control_dir / "server_ready"),
                "--drop-release-claim",
                LOST_REPLY_CLAIM_TARGET,
            ],
            log_path=server_log,
        )
        _wait_for_file(
            control_dir / "server_ready",
            process=server_process,
            log_path=server_log,
        )
        client_process, client_handle = _start_worker(
            [
                "--role",
                "release-loss",
                "--endpoint",
                isolated_router.endpoint,
                "--site-id",
                "site-a",
                "--control-dir",
                str(control_dir),
                "--report",
                str(control_dir / "client.json"),
            ],
            log_path=client_log,
        )
        _wait_process("release-loss client", client_process, log_path=client_log)
        client_report = _load_report(control_dir / "client.json")
        assert client_report["lost_request_acquire"] == "GRANTED"
        assert client_report["lost_request_get_claim_before"] == "GRANTED"
        assert client_report["lost_request_release"] == "RELEASED"
        assert client_report["lost_request_get_claim_after"] == "CLOSED"
        assert client_report["lost_reply_acquire"] == "GRANTED"
        assert client_report["lost_reply_error"] == "ServiceTimeoutError"
        assert client_report["lost_reply_result_unknown"] is True
        assert client_report["lost_reply_get_claim"] == "CLOSED"
        assert client_report["new_owner_acquire"] == "GRANTED"
        assert client_report["new_owner_summary"] == {
            "status": "OCCUPIED",
            "owner_task_id": "task-t2",
            "ref_count": 1,
        }
        assert client_report["new_owner_get_claim"] == "GRANTED"

        _stop_process(
            server_process,
            name="resource server",
            log_path=server_log,
        )
        server_process = None
        server_report = _load_report(control_dir / "server.json")
        bindings = RESOURCE_SERVICE_BINDINGS
        assert server_report["handler_entries"] == {
            bindings.acquire.uid: 3,
            bindings.release.uid: 2,
            bindings.withdraw.uid: 0,
            bindings.get.uid: 1,
            bindings.get_claim.uid: 4,
        }
        assert server_report["dropped_reply_count"] == 1
        assert server_report["runtime_closed"] is True
        assert server_report["session_open_after_runtime"] is True
        assert server_report["session_closed"] is True
        assert server_report["active"] == [
            {
                "site_id": "site-a",
                "resource_id": LOST_REPLY_RESOURCE,
                "owner_task_id": "task-t2",
                "claim_ids": [LOST_REPLY_NEW_CLAIM],
                "ref_count": 1,
            }
        ]
        recent = _list_of_mappings(server_report["recent"], label="server recent")
        recent_decisions = {
            (row["resource_id"], row["task_id"], row["claim_id"]): row["decision"] for row in recent
        }
        assert recent_decisions[(LOST_REQUEST_RESOURCE, "task-t1", LOST_REQUEST_CLAIM)] == (
            "RELEASED"
        )
        assert (
            recent_decisions[(LOST_REPLY_RESOURCE, "task-t1", LOST_REPLY_CLAIM_TARGET)]
            == "RELEASED"
        )
        await _assert_no_residual_service(
            isolated_router.endpoint,
            resource_id=LOST_REPLY_RESOURCE,
        )
    finally:
        try:
            _stop_process(
                client_process,
                name="release-loss client",
                log_path=client_log,
                require_success=False,
            )
        finally:
            if client_handle is not None:
                client_handle.close()
        try:
            _stop_process(
                server_process,
                name="resource server",
                log_path=server_log,
                require_success=False,
            )
        finally:
            if server_handle is not None:
                server_handle.close()


@pytest.mark.asyncio
async def test_a312_lost_acquire_reply_withdraw_other_resource_and_shutdown(
    isolated_router: RouterEndpoint,
    tmp_path: Path,
) -> None:
    """A3-12: dropped grant reply, one Withdraw, sibling preserved, five endpoints, clean close."""
    control_dir = tmp_path / "control"
    control_dir.mkdir()
    server_log = tmp_path / "server.log"
    client_log = tmp_path / "client.log"
    server_process: subprocess.Popen[bytes] | None = None
    server_handle: BinaryIO | None = None
    client_process: subprocess.Popen[bytes] | None = None
    client_handle: BinaryIO | None = None
    try:
        server_process, server_handle = _start_worker(
            [
                "--role",
                "server",
                "--endpoint",
                isolated_router.endpoint,
                "--site-id",
                "site-a",
                "--retention-s",
                "60",
                "--control-dir",
                str(control_dir),
                "--report",
                str(control_dir / "server.json"),
                "--ready-file",
                str(control_dir / "server_ready"),
                "--drop-acquire-claim",
                LOST_ACQUIRE_CLAIM_TARGET,
            ],
            log_path=server_log,
        )
        _wait_for_file(
            control_dir / "server_ready",
            process=server_process,
            log_path=server_log,
        )
        client_process, client_handle = _start_worker(
            [
                "--role",
                "withdraw-after-lost-acquire",
                "--endpoint",
                isolated_router.endpoint,
                "--site-id",
                "site-a",
                "--control-dir",
                str(control_dir),
                "--report",
                str(control_dir / "client.json"),
            ],
            log_path=client_log,
        )
        _wait_process("withdraw client", client_process, log_path=client_log)
        client_report = _load_report(control_dir / "client.json")
        assert client_report["parent_acquire"] == "GRANTED"
        assert client_report["child_acquire_error"] == "ServiceTimeoutError"
        assert client_report["child_acquire_result_unknown"] is True
        assert client_report["child_withdraw"] == "CLOSED"
        assert client_report["child_get_claim"] == "CLOSED"
        assert client_report["parent_get"] == {
            "status": "OCCUPIED",
            "owner_task_id": "task-t1",
            "ref_count": 1,
        }
        assert client_report["parent_get_claim"] == "GRANTED"
        assert client_report["other_acquire"] == "GRANTED"
        assert client_report["other_release"] == "RELEASED"
        assert client_report["other_get"] == {
            "status": "FREE",
            "owner_task_id": None,
            "ref_count": None,
        }
        assert client_report["endpoints_used"] == [
            "resources/acquire",
            "resources/release",
            "resources/withdraw",
            "resources/get",
            "resources/get_claim",
        ]

        _stop_process(
            server_process,
            name="resource server",
            log_path=server_log,
        )
        server_process = None
        server_report = _load_report(control_dir / "server.json")
        bindings = RESOURCE_SERVICE_BINDINGS
        assert server_report["handler_entries"] == {
            bindings.acquire.uid: 3,
            bindings.release.uid: 1,
            bindings.withdraw.uid: 1,
            bindings.get.uid: 2,
            bindings.get_claim.uid: 2,
        }
        assert server_report["dropped_reply_count"] == 1
        assert server_report["runtime_closed"] is True
        assert server_report["session_open_after_runtime"] is True
        assert server_report["session_closed"] is True
        assert server_report["active"] == [
            {
                "site_id": "site-a",
                "resource_id": LOST_ACQUIRE_RESOURCE,
                "owner_task_id": "task-t1",
                "claim_ids": [LOST_ACQUIRE_CLAIM_PARENT],
                "ref_count": 1,
            }
        ]
        recent = _list_of_mappings(server_report["recent"], label="server recent")
        recent_decisions = {
            (row["resource_id"], row["task_id"], row["claim_id"]): row["decision"] for row in recent
        }
        assert (
            recent_decisions[(LOST_ACQUIRE_RESOURCE, "task-t1", LOST_ACQUIRE_CLAIM_TARGET)]
            == "WITHDRAWN"
        )
        assert (
            recent_decisions[(LOST_ACQUIRE_OTHER_RESOURCE, "task-t1", LOST_ACQUIRE_CLAIM_OTHER)]
            == "RELEASED"
        )
        await _assert_no_residual_service(
            isolated_router.endpoint,
            resource_id=LOST_ACQUIRE_RESOURCE,
        )
    finally:
        try:
            _stop_process(
                client_process,
                name="withdraw client",
                log_path=client_log,
                require_success=False,
            )
        finally:
            if client_handle is not None:
                client_handle.close()
        try:
            _stop_process(
                server_process,
                name="resource server",
                log_path=server_log,
                require_success=False,
            )
        finally:
            if server_handle is not None:
                server_handle.close()
