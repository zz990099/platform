"""Local site markers, process control files, and watcher tests."""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from command_platform_runtime import (
    ControlDecision,
    SiteAdmissionGate,
    SiteAdmissionSnapshot,
    SiteControlError,
    SiteControlStore,
    SiteControlWatcher,
    SiteDrainingError,
    SiteState,
)
from command_platform_runtime.site_control import LocalCommand

pytestmark = pytest.mark.unit


def _store(tmp_path: Path) -> SiteControlStore:
    root = tmp_path / "runtime"
    (root / "site").mkdir(parents=True)
    (root / "site").chmod(0o755)
    for role in ("task-control", "device-manager", "resource-manager", "web-gateway"):
        role_dir = root / role
        role_dir.mkdir()
        role_dir.chmod(0o700)
    return SiteControlStore(root)


async def _wait_until(predicate: Callable[[], bool], *, timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not reached before timeout")
        await asyncio.sleep(0.01)


def test_gate_fails_closed_until_ready_and_expires_with_injected_clock() -> None:
    now = [100.0]
    gate = SiteAdmissionGate(clock=lambda: now[0])
    assert gate.enabled
    assert not gate.accepting
    assert gate.snapshot is not None
    assert gate.snapshot.state is SiteState.NOT_READY

    gate.apply(
        SiteAdmissionSnapshot(
            state=SiteState.READY,
            reason="READY",
            generation=None,
            ready_until=105.0,
            observed_at=100.0,
        )
    )
    assert gate.accepting
    now[0] = 105.0
    assert not gate.accepting

    disabled = SiteAdmissionGate(enabled=False)
    assert disabled.accepting
    assert disabled.snapshot is None
    disabled.apply(gate.snapshot)
    assert disabled.snapshot is None
    with pytest.raises(TypeError, match="clock"):
        SiteAdmissionGate(clock=object())  # type: ignore[arg-type]


def test_marker_priority_fault_over_draining_over_ready_and_first_fault_is_retained(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    programs = ("zenoh-router", "resource-manager", "device-manager", "task-control", "web-gateway")
    ready = store.write_ready(
        site_id="site-a",
        router_endpoint="tls/127.0.0.1:7447",
        ttl_s=20.0,
        programs=programs,
        now=100.0,
    )
    assert ready is not None
    snapshot = store.snapshot(
        now=101.0,
        expected_site_id="site-a",
        expected_router_endpoint="tls/127.0.0.1:7447",
    )
    assert snapshot.state is SiteState.READY
    assert snapshot.accepting_at(101.0)
    assert not snapshot.accepting_at(120.0)

    draining = store.begin_draining(now=102.0)
    assert store.begin_draining(now=103.0) == draining
    assert (
        store.write_ready(
            site_id="site-a",
            router_endpoint="tls/127.0.0.1:7447",
            ttl_s=20.0,
            programs=programs,
            now=104.0,
        )
        is None
    )
    draining_snapshot = store.snapshot(now=104.0)
    assert draining_snapshot.state is SiteState.DRAINING
    assert draining_snapshot.generation == draining["generation"]
    with pytest.raises(SiteDrainingError):
        store.record_fault(program="device-manager", reason="EXITED")

    other = _store(tmp_path / "other")
    first = other.record_fault(
        program="resource-manager",
        reason="EXITED",
        detail="first",
        now=200.0,
    )
    second = other.record_fault(
        program="device-manager",
        reason="EXITED",
        detail="second",
        now=201.0,
    )
    assert second == first
    other.begin_draining(now=202.0)
    fault_snapshot = other.snapshot(now=203.0)
    assert fault_snapshot.state is SiteState.FAULT
    assert fault_snapshot.generation == first["generation"]


def test_snapshot_rejects_missing_invalid_mismatched_expired_and_symlink_markers(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    assert store.snapshot(now=10.0).reason == "READY_MISSING"

    ready_path = store.site_dir / "ready.json"
    ready_path.write_text("not-json", encoding="utf-8")
    assert store.snapshot(now=10.0).reason == "READY_INVALID"

    ready_path.write_text(
        json.dumps(
            {
                "version": 1,
                "site_id": "site-a",
                "router_endpoint": "tcp/127.0.0.1:7447",
                "valid_until_monotonic": 50.0,
            }
        ),
        encoding="utf-8",
    )
    assert store.snapshot(now=10.0, expected_site_id="other").reason == "SITE_MISMATCH"
    assert (
        store.snapshot(now=10.0, expected_router_endpoint="tcp/127.0.0.1:1").reason
        == "ROUTER_MISMATCH"
    )
    expired = store.snapshot(now=50.0)
    assert expired.state is SiteState.NOT_READY
    assert expired.reason == "READY_EXPIRED"
    assert expired.ready_until == 50.0

    ready_path.write_text(
        json.dumps({"version": 1, "valid_until_monotonic": "bad"}),
        encoding="utf-8",
    )
    assert store.snapshot(now=10.0).reason == "READY_INVALID"

    ready_path.unlink()
    target = tmp_path / "target.json"
    target.write_text("{}", encoding="utf-8")
    ready_path.symlink_to(target)
    assert store.snapshot(now=10.0).reason == "READY_INVALID"

    fault_path = store.site_dir / "fault.json"
    fault_path.write_text("{", encoding="utf-8")
    invalid_fault = store.snapshot(now=10.0)
    assert invalid_fault.state is SiteState.FAULT
    assert invalid_fault.reason == "FAULT_MARKER_INVALID"

    draining_path = store.site_dir / "draining.json"
    draining_path.write_text(
        json.dumps({"version": 1, "generation": None}),
        encoding="utf-8",
    )
    fault_path.unlink()
    invalid_draining = store.snapshot(now=10.0)
    assert invalid_draining.state is SiteState.DRAINING
    assert invalid_draining.reason == "DRAINING_MARKER_INVALID"
    assert invalid_draining.generation is None


def test_invalid_existing_markers_and_input_validation(tmp_path: Path) -> None:
    store = _store(tmp_path)
    (store.site_dir / "draining.json").write_text("{", encoding="utf-8")
    with pytest.raises(SiteControlError, match="draining marker"):
        store.begin_draining()
    (store.site_dir / "draining.json").write_text(
        json.dumps({"version": 1, "generation": ""}),
        encoding="utf-8",
    )
    with pytest.raises(SiteControlError, match="no generation"):
        store.begin_draining()

    (store.site_dir / "draining.json").unlink()
    (store.site_dir / "fault.json").write_text("{", encoding="utf-8")
    retained = store.record_fault(program="task-control", reason="EXITED", now=1.0)
    assert retained["reason"] == "FAULT_MARKER_INVALID"
    assert retained["generation"] is None

    with pytest.raises(ValueError, match="site_id"):
        store.write_ready(site_id="", router_endpoint="tcp/x", ttl_s=1.0, programs=())
    with pytest.raises(ValueError, match="ttl_s"):
        store.write_ready(site_id="s", router_endpoint="tcp/x", ttl_s=0.0, programs=())
    with pytest.raises(ValueError, match="now"):
        store.snapshot(now=math.nan)
    with pytest.raises(ValueError, match="role"):
        store.role_dir("../escape")
    with pytest.raises(ValueError, match="command"):
        store.write_command("task-control", "")
    with pytest.raises(ValueError, match="mapping"):
        store.write_status("task-control", ["not-a-mapping"])  # type: ignore[arg-type]


def test_status_admission_command_and_result_round_trip(tmp_path: Path) -> None:
    store = _store(tmp_path)
    status = store.write_status("resource-manager", {"active_claims": 0, "pid": 12})
    assert status["role"] == "resource-manager"
    stale = store.read_status(
        "resource-manager",
        max_age_s=1.0,
        now=cast(float, status["updated_at_monotonic"]) + 2.0,
    )
    assert stale is None
    assert store.read_status("resource-manager", max_age_s=5.0) is not None
    assert store.read_status("missing-role", max_age_s=5.0) is None

    snapshot = SiteAdmissionSnapshot(
        state=SiteState.DRAINING,
        reason="NORMAL_STOP",
        generation="gen-1",
        ready_until=None,
        observed_at=10.0,
    )
    confirmation = store.write_admission_confirmation(
        "task-control",
        accepting=False,
        snapshot=snapshot,
    )
    assert confirmation["marker_generation"] == "gen-1"
    assert store.read_admission_confirmation("task-control") == confirmation
    with pytest.raises(TypeError, match="boolean"):
        store.write_admission_confirmation(
            "task-control",
            accepting=0,  # type: ignore[arg-type]
            snapshot=snapshot,
        )

    command = store.write_command("device-manager", "stop_accepting", request_id="req-1")
    assert store.read_command("device-manager") == command
    decision = ControlDecision(False, "ACTIVE_GOALS", {"active_goals": 1})
    result = store.write_command_result(
        "device-manager",
        command=command,
        decision=decision,
    )
    assert store.read_command_result("device-manager", request_id="req-1") == result
    assert store.read_command_result("device-manager", request_id="other") is None
    with pytest.raises(TypeError, match="boolean"):
        store.write_command_result(
            "device-manager",
            command=command,
            decision=ControlDecision(1, "BAD"),  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="mapping"):
        store.write_command_result(
            "device-manager",
            command=command,
            decision=ControlDecision(False, "BAD", ["not-a-mapping"]),  # type: ignore[arg-type]
        )

    command_path = store.role_dir("device-manager") / "command.json"
    command_path.write_text("{", encoding="utf-8")
    with pytest.raises(SiteControlError, match="command marker"):
        store.read_command("device-manager")
    command_path.write_text(
        json.dumps(
            {
                "version": 1,
                "request_id": "r",
                "command": "unsupported",
                "requested_at_monotonic": 1.0,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(SiteControlError, match="command record"):
        store.read_command("device-manager")


@pytest.mark.asyncio
async def test_watcher_applies_markers_writes_status_and_handles_commands(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    gate = SiteAdmissionGate()
    snapshots: list[SiteAdmissionSnapshot] = []
    decisions = iter(
        [
            ControlDecision(False, "ACTIVE_GOALS", {"active_goals": 1}),
            ControlDecision(True, "CLOSED", {"active_goals": 0}),
        ]
    )

    async def handle(command: LocalCommand) -> ControlDecision:
        if command.command == "stop_accepting":
            return next(decisions)
        return next(decisions)

    watcher = SiteControlWatcher(
        store,
        "device-manager",
        gate=gate,
        status_factory=lambda: {
            "pid": 99,
            "accepting": gate.accepting,
            "state": gate.snapshot.state.value if gate.snapshot is not None else "NONE",
        },
        command_handler=handle,
        on_snapshot=snapshots.append,
        poll_interval_s=0.01,
    )
    task = asyncio.create_task(watcher.run())
    try:
        await _wait_until(lambda: store.read_status("device-manager", max_age_s=5.0) is not None)
        assert snapshots
        assert not gate.accepting

        store.write_ready(
            site_id="site-a",
            router_endpoint="tls/127.0.0.1:7447",
            ttl_s=30.0,
            programs=("p1",),
        )
        await _wait_until(lambda: gate.accepting)

        store.begin_draining()
        await _wait_until(lambda: not gate.accepting)
        stop_command = store.write_command("device-manager", "stop_accepting")
        await _wait_until(
            lambda: (
                store.read_command_result(
                    "device-manager",
                    request_id=stop_command.request_id,
                )
                is not None
            )
        )
        stop_result = store.read_command_result(
            "device-manager",
            request_id=stop_command.request_id,
        )
        assert stop_result is not None and stop_result["accepted"] is False
        assert not task.done()

        close_command = store.write_command("device-manager", "close")
        closed = await asyncio.wait_for(task, timeout=2.0)
        assert closed == close_command
        close_result = store.read_command_result(
            "device-manager",
            request_id=close_command.request_id,
        )
        assert close_result is not None and close_result["accepted"] is True
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_watcher_handles_unsupported_and_failing_commands(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)

    async def fail(_command: LocalCommand) -> ControlDecision:
        raise RuntimeError("handler failed")

    watcher = SiteControlWatcher(
        store,
        "task-control",
        command_handler=fail,
        poll_interval_s=0.01,
    )
    task = asyncio.create_task(watcher.run())
    try:
        command = store.write_command("task-control", "stop_accepting", request_id="r1")
        await _wait_until(
            lambda: (
                store.read_command_result("task-control", request_id=command.request_id) is not None
            )
        )
        result = store.read_command_result("task-control", request_id=command.request_id)
        assert result is not None
        assert result["accepted"] is False
        assert result["reason"] == "RuntimeError"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    unsupported = SiteControlWatcher(store, "task-control", poll_interval_s=0.01)
    unsupported_task = asyncio.create_task(unsupported.run())
    try:
        command = store.write_command("task-control", "close", request_id="r2")
        await _wait_until(
            lambda: (
                store.read_command_result("task-control", request_id=command.request_id) is not None
            )
        )
        result = store.read_command_result("task-control", request_id=command.request_id)
        assert result is not None and result["reason"] == "UNSUPPORTED_COMMAND"
    finally:
        unsupported_task.cancel()
        await asyncio.gather(unsupported_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_watcher_finishes_accepted_close_when_result_write_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An executed close must exit even when its receipt cannot be persisted."""
    store = _store(tmp_path)

    async def accept_close(_command: LocalCommand) -> ControlDecision:
        return ControlDecision(True, "CLOSED")

    def fail_write(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise OSError("receipt storage unavailable")

    monkeypatch.setattr(store, "write_command_result", fail_write)
    watcher = SiteControlWatcher(
        store,
        "device-manager",
        command_handler=accept_close,
        poll_interval_s=0.01,
    )
    task = asyncio.create_task(watcher.run())
    try:
        command = store.write_command("device-manager", "close", request_id="close-1")
        completed = await asyncio.wait_for(task, timeout=2.0)
        assert completed == command
        assert store.read_command_result("device-manager", request_id="close-1") is None
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
