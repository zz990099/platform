"""Device Manager process configuration and entrypoint tests."""

from __future__ import annotations

import asyncio
import json
import runpy
import signal
import sys
import warnings
from pathlib import Path
from typing import Any, cast

import pytest

import device_manager.__main__ as main_module
import device_manager.runtime as runtime_module
from command_platform_runtime import LocalCommand
from command_platform_sdk import ActiveGoalsError
from device_manager import (
    DeviceManagerProcessConfig,
    load_device_manager_process_config,
    parse_device_manager_config,
    parse_device_manager_process_config,
)
from device_manager.errors import ConfigurationError

pytestmark = pytest.mark.unit


class _FakeSession:
    def __init__(self) -> None:
        self.closed = False
        self.close_count = 0

    def close(self) -> None:
        self.close_count += 1
        self.closed = True

    def is_closed(self) -> bool:
        return self.closed


class _FakeRuntime:
    def __init__(self, *, first_close_blocked: bool) -> None:
        self.is_closed = False
        self.first_close_blocked = first_close_blocked
        self.close_attempts = 0

    async def close(self) -> None:
        self.close_attempts += 1
        if self.first_close_blocked and self.close_attempts == 1:
            raise ActiveGoalsError({"navigation/navigate": 1})
        self.is_closed = True


class _ControlRuntime:
    def __init__(self) -> None:
        self.accepting_goals = True
        self.active_goal_counts: dict[str, int] = {}
        self.pending_claim_count = 0
        self.is_closed = False

    def stop_accepting_goals(self) -> None:
        self.accepting_goals = False

    async def close(self) -> None:
        self.is_closed = True


class _ImmediateSignalLoop:
    def __init__(self) -> None:
        self.added: list[signal.Signals] = []
        self.removed: list[signal.Signals] = []

    def add_signal_handler(self, sig: signal.Signals, callback: Any) -> None:
        self.added.append(sig)
        callback()

    def remove_signal_handler(self, sig: signal.Signals) -> None:
        self.removed.append(sig)


def _valid_process_mapping() -> dict[str, object]:
    return {
        "site_id": "site-a",
        "router": {"endpoint": "tcp/127.0.0.1:7447"},
        "resources": {"bus": {"type": "mock_transport"}},
        "adapters": [
            {
                "name": "site",
                "type": "mock",
                "config": {"discovery": "discovery", "transport": "bus", "group": "site"},
            }
        ],
    }


def _config() -> DeviceManagerProcessConfig:
    return parse_device_manager_process_config(_valid_process_mapping())


def test_process_config_parses_site_router_and_manager_sections(tmp_path: Path) -> None:
    """The process wrapper keeps core resources/adapters under the existing parser."""
    raw = _valid_process_mapping()
    parsed = _config()
    assert parsed.site_id == "site-a"
    assert parsed.router_endpoint == "tcp/127.0.0.1:7447"
    assert parsed.manager == parse_device_manager_config(
        {"resources": raw["resources"], "adapters": raw["adapters"]}
    )

    path = tmp_path / "device-manager.yaml"
    path.write_text(
        "site_id: site-a\n"
        "router: {endpoint: tcp/127.0.0.1:7447}\n"
        "resources:\n"
        "  bus: {type: mock_transport}\n"
        "adapters:\n"
        "  - name: site\n"
        "    type: mock\n"
        "    config: {discovery: discovery, transport: bus, group: site}\n",
        encoding="utf-8",
    )
    assert load_device_manager_process_config(path) == parsed


@pytest.mark.parametrize(
    ("raw", "fragment"),
    [
        ([], "must be a mapping"),
        ({**_valid_process_mapping(), "extra": True}, "unknown fields"),
        ({**_valid_process_mapping(), "site_id": " "}, "site_id must be a non-empty string"),
        ({**_valid_process_mapping(), "router": []}, "router must be a mapping"),
        (
            {**_valid_process_mapping(), "router": {"endpoint": "tcp/127.0.0.1:7447", "x": 1}},
            "router contains unknown fields",
        ),
        (
            {**_valid_process_mapping(), "router": {"endpoint": " "}},
            "router.endpoint must be a non-empty string",
        ),
        ({**_valid_process_mapping(), "resources": []}, "resources must be a mapping"),
        ({**_valid_process_mapping(), "adapters": {}}, "adapters must be a list"),
    ],
)
def test_process_config_rejects_invalid_values(raw: object, fragment: str) -> None:
    """Site, Router and nested core configuration fail closed with concrete fields."""
    with pytest.raises(ConfigurationError, match=fragment):
        parse_device_manager_process_config(cast(Any, raw))


def test_process_config_loader_rejects_bad_yaml_and_duplicates(tmp_path: Path) -> None:
    """YAML parsing retains duplicate-key and malformed-file failures."""
    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text("router: [\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="invalid YAML"):
        load_device_manager_process_config(bad_yaml)

    duplicate = tmp_path / "duplicate.yaml"
    duplicate.write_text(
        "site_id: site-a\n"
        "site_id: site-b\n"
        "router: {endpoint: tcp/127.0.0.1:7447}\n"
        "resources: {}\n"
        "adapters: []\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError, match="duplicate key 'site_id'"):
        load_device_manager_process_config(duplicate)

    with pytest.raises(ConfigurationError, match="cannot read config file"):
        load_device_manager_process_config(tmp_path / "missing.yaml")


@pytest.mark.asyncio
@pytest.mark.parametrize("first_close_blocked", [False, True])
@pytest.mark.parametrize("with_ready_file", [False, True])
async def test_serve_drains_active_goals_and_closes_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    first_close_blocked: bool,
    with_ready_file: bool,
) -> None:
    """SIGTERM waits for active goals instead of cancelling and reports readiness."""
    config = _config()
    session = _FakeSession()
    runtime = _FakeRuntime(first_close_blocked=first_close_blocked)
    fake_loop = _ImmediateSignalLoop()

    async def fake_open_session(session_config: object) -> _FakeSession:
        del session_config
        return session

    async def fake_start(
        manager: object,
        *,
        session: object,
        site_id: str,
    ) -> _FakeRuntime:
        assert manager == config.manager
        assert isinstance(session, _FakeSession)
        assert site_id == "site-a"
        return runtime

    monkeypatch.setattr(main_module, "open_session", fake_open_session)
    monkeypatch.setattr(runtime_module.DeviceManagerRuntime, "start", fake_start)
    monkeypatch.setattr(asyncio, "get_running_loop", lambda: fake_loop)
    ready_file = tmp_path / "ready.json" if with_ready_file else None

    await main_module._serve(  # pyright: ignore[reportPrivateUsage]
        config,
        ready_file,
    )

    assert fake_loop.added == [signal.SIGINT, signal.SIGTERM]
    assert fake_loop.removed == [signal.SIGINT, signal.SIGTERM]
    assert runtime.is_closed
    assert runtime.close_attempts == (2 if first_close_blocked else 1)
    assert session.closed
    assert session.close_count == 1
    if with_ready_file:
        assert ready_file is not None
        payload = json.loads(ready_file.read_text(encoding="utf-8"))
        assert payload["site_id"] == "site-a"
        assert payload["router_endpoint"] == "tcp/127.0.0.1:7447"
        assert payload["services"] == ["devices/list", "devices/get"]
        assert payload["state_uid"] == "devices/state"


@pytest.mark.asyncio
async def test_serve_cleans_up_session_when_runtime_start_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed runtime startup still closes the owned Session."""
    session = _FakeSession()

    async def fake_open_session(session_config: object) -> _FakeSession:
        del session_config
        return session

    async def failing_start(
        manager: object,
        *,
        session: object,
        site_id: str,
    ) -> _FakeRuntime:
        del manager, session, site_id
        raise RuntimeError("start failed")

    monkeypatch.setattr(main_module, "open_session", fake_open_session)
    monkeypatch.setattr(runtime_module.DeviceManagerRuntime, "start", failing_start)

    with pytest.raises(RuntimeError, match="start failed"):
        await main_module._serve(_config(), None)  # pyright: ignore[reportPrivateUsage]
    assert session.closed


@pytest.mark.asyncio
async def test_serve_propagates_session_open_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Failure before Session creation exits without attempting shutdown."""

    async def failing_open(session_config: object) -> _FakeSession:
        del session_config
        raise RuntimeError("open failed")

    monkeypatch.setattr(main_module, "open_session", failing_open)
    with pytest.raises(RuntimeError, match="open failed"):
        await main_module._serve(_config(), None)  # pyright: ignore[reportPrivateUsage]


@pytest.mark.asyncio
async def test_control_command_refuses_active_or_pending_work_before_close() -> None:
    """Deployment close waits for active Goals and unverified Claims while closing no handlers."""
    runtime = _ControlRuntime()
    handle_control = main_module._handle_control_command  # pyright: ignore[reportPrivateUsage]
    command = LocalCommand(
        request_id="drain-1",
        command="stop_accepting",
        requested_at_monotonic=1.0,
    )
    prepared = await handle_control(runtime, command)
    assert prepared.accepted is True
    assert prepared.reason == "STOPPED_ACCEPTING"
    assert not runtime.accepting_goals

    close_command = LocalCommand(
        request_id="close-1",
        command="close",
        requested_at_monotonic=2.0,
    )
    runtime.active_goal_counts = {"navigation/navigate": 1}
    active = await handle_control(runtime, close_command)
    assert active.accepted is False
    assert active.reason == "ACTIVE_GOALS"
    assert not runtime.is_closed

    runtime.active_goal_counts = {}
    runtime.pending_claim_count = 1
    pending = await handle_control(runtime, close_command)
    assert pending.accepted is False
    assert pending.reason == "PENDING_CLAIMS"
    assert not runtime.is_closed

    runtime.pending_claim_count = 0
    closed = await handle_control(runtime, close_command)
    assert closed.accepted is True
    assert closed.reason == "CLOSED"
    assert runtime.is_closed

    unsupported = await handle_control(
        runtime,
        LocalCommand(
            request_id="bad-1",
            command="bogus",
            requested_at_monotonic=3.0,
        ),
    )
    assert unsupported.accepted is False
    assert unsupported.reason == "UNSUPPORTED_COMMAND"


def test_main_returns_controlled_configuration_and_runtime_codes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Invalid config returns 2; interruption and runtime failures return 0/1."""
    missing = tmp_path / "missing.yaml"
    assert main_module.main(["--config", str(missing)]) == 2
    assert "device manager configuration error" in capsys.readouterr().err

    config_path = tmp_path / "valid.yaml"
    config_path.write_text(
        "site_id: site-a\nrouter: {endpoint: tcp/127.0.0.1:7447}\nresources: {}\nadapters: []\n",
        encoding="utf-8",
    )

    async def interrupted(
        config: DeviceManagerProcessConfig,
        ready_file: Path | None,
    ) -> None:
        del config, ready_file
        raise KeyboardInterrupt

    monkeypatch.setattr(main_module, "_serve", interrupted)
    assert main_module.main(["--config", str(config_path)]) == 0

    async def failed(
        config: DeviceManagerProcessConfig,
        ready_file: Path | None,
    ) -> None:
        del config, ready_file
        raise RuntimeError("boom")

    monkeypatch.setattr(main_module, "_serve", failed)
    assert main_module.main(["--config", str(config_path)]) == 1
    assert "device manager failed: RuntimeError: boom" in capsys.readouterr().err

    seen_ready: list[Path | None] = []

    async def succeeded(
        config: DeviceManagerProcessConfig,
        ready_file: Path | None,
    ) -> None:
        del config
        seen_ready.append(ready_file)

    ready_path = tmp_path / "ready.json"
    monkeypatch.setattr(main_module, "_serve", succeeded)
    assert (
        main_module.main(
            [
                "--config",
                str(config_path),
                "--ready-file",
                str(ready_path),
            ]
        )
        == 0
    )
    assert seen_ready == [ready_path]


def test_module_entrypoint_exits_with_configuration_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Running the module entrypoint delegates to main and preserves its exit code."""
    missing = tmp_path / "missing.yaml"
    monkeypatch.setattr(
        sys,
        "argv",
        ["python -m device_manager", "--config", str(missing)],
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        with pytest.raises(SystemExit) as exited:
            runpy.run_module("device_manager", run_name="__main__")
    assert exited.value.code == 2


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ({}, (4096, 3600.0)),
        ({"max_goals": 128}, (128, 3600.0)),
        ({"result_timeout": 90}, (4096, 90.0)),
        ({"max_goals": 4, "result_timeout": 5.5}, (4, 5.5)),
    ],
)
def test_action_server_limits_from_core_and_process_yaml(
    settings: dict[str, object], expected: tuple[int, float], tmp_path: Path
) -> None:
    """One configuration path controls limits for both host and process."""
    raw = _valid_process_mapping()
    raw["action_server"] = settings
    core = parse_device_manager_config({"action_server": settings})
    process = parse_device_manager_process_config(raw)
    assert (core.action_max_goals, core.action_result_timeout_s) == expected
    assert (process.manager.action_max_goals, process.manager.action_result_timeout_s) == expected

    path = tmp_path / "manager.yaml"
    path.write_text(
        "site_id: site-a\nrouter: {endpoint: tcp/127.0.0.1:7447}\n"
        f"action_server: {json.dumps(settings)}\n",
        encoding="utf-8",
    )
    loaded = load_device_manager_process_config(path)
    assert (loaded.manager.action_max_goals, loaded.manager.action_result_timeout_s) == expected


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        (None, "action_server must be a mapping"),
        ({"unexpected": 2}, "action_server contains unknown fields"),
        ({"max_goals": True}, "action_server.max_goals"),
        ({"max_goals": 0}, "action_server.max_goals"),
        ({"max_goals": -1}, "action_server.max_goals"),
        ({"max_goals": 1.5}, "action_server.max_goals"),
        ({"max_goals": "4"}, "action_server.max_goals"),
        ({"result_timeout": True}, "action_server.result_timeout"),
        ({"result_timeout": "5"}, "action_server.result_timeout"),
        ({"result_timeout": 0}, "action_server.result_timeout"),
        ({"result_timeout": -1}, "action_server.result_timeout"),
        ({"result_timeout": float("inf")}, "action_server.result_timeout"),
        ({"result_timeout": float("nan")}, "action_server.result_timeout"),
        ({"result_timeout": 10**400}, "action_server.result_timeout"),
    ],
)
def test_action_server_limits_reject_invalid_values(settings: object, message: str) -> None:
    with pytest.raises(ConfigurationError, match=message):
        parse_device_manager_config({"action_server": settings})
    with pytest.raises(ConfigurationError, match=message):
        parse_device_manager_process_config({**_valid_process_mapping(), "action_server": settings})
