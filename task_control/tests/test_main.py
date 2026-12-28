"""Task Control process entrypoint and shutdown tests."""

from __future__ import annotations

import asyncio
import json
import runpy
import signal
import sys
import warnings
from pathlib import Path
from typing import Any

import pytest

import task_control.__main__ as main_module
import task_control.server as server_module
from task_control import ActiveTasksError, TaskControlConfig

pytestmark = pytest.mark.unit


class _FakeSession:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _FakeRuntime:
    def __init__(self, *, first_close_blocked: bool) -> None:
        self.is_closed = False
        self.accepting = True
        self.first_close_blocked = first_close_blocked
        self.close_attempts = 0
        self.wait_calls = 0

    def stop_accepting(self) -> None:
        self.accepting = False

    async def close(self) -> None:
        self.close_attempts += 1
        if self.first_close_blocked and self.close_attempts == 1:
            raise ActiveTasksError(1)
        self.is_closed = True

    async def wait_until_no_active(self) -> None:
        self.wait_calls += 1
        self.first_close_blocked = False


class _ImmediateSignalLoop:
    def __init__(self) -> None:
        self.added: list[signal.Signals] = []
        self.removed: list[signal.Signals] = []

    def add_signal_handler(self, sig: signal.Signals, callback: Any) -> None:
        self.added.append(sig)
        callback()

    def remove_signal_handler(self, sig: signal.Signals) -> None:
        self.removed.append(sig)


def _config() -> TaskControlConfig:
    return TaskControlConfig(
        max_tasks=10,
        result_timeout_s=30.0,
        router_endpoint="tcp/127.0.0.1:7447",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("first_close_blocked", [False, True])
@pytest.mark.parametrize("with_ready_file", [False, True])
async def test_serve_waits_for_active_tasks_and_closes_owned_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    first_close_blocked: bool,
    with_ready_file: bool,
) -> None:
    """Signals stop admission; active tasks are awaited before Node and Session close."""
    session = _FakeSession()
    runtime = _FakeRuntime(first_close_blocked=first_close_blocked)
    fake_loop = _ImmediateSignalLoop()

    async def fake_open_session(config: object) -> _FakeSession:
        del config
        return session

    async def fake_start(config: TaskControlConfig, *, session: object) -> _FakeRuntime:
        assert config == _config()
        assert isinstance(session, _FakeSession)
        return runtime

    monkeypatch.setattr(main_module, "open_session", fake_open_session)
    monkeypatch.setattr(server_module.TaskControlServer, "start", fake_start)
    monkeypatch.setattr(asyncio, "get_running_loop", lambda: fake_loop)
    ready_file = tmp_path / "ready.json" if with_ready_file else None

    await main_module._serve(  # pyright: ignore[reportPrivateUsage]
        _config(),
        ready_file,
    )

    assert fake_loop.added == [signal.SIGINT, signal.SIGTERM]
    assert fake_loop.removed == [signal.SIGINT, signal.SIGTERM]
    assert not runtime.accepting
    assert runtime.is_closed
    assert runtime.close_attempts == (2 if first_close_blocked else 1)
    assert runtime.wait_calls == (1 if first_close_blocked else 0)
    assert session.closed
    if with_ready_file:
        assert ready_file is not None
        payload = json.loads(ready_file.read_text(encoding="utf-8"))
        assert payload["router_endpoint"] == "tcp/127.0.0.1:7447"
        assert payload["state_uid"] == "tasks/state"
        assert payload["services"] == [
            "tasks/submit",
            "tasks/get",
            "tasks/list",
            "tasks/cancel",
            "tasks/list_types",
        ]


@pytest.mark.asyncio
async def test_serve_cleans_up_when_session_open_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failure before Session creation skips runtime and Session cleanup safely."""

    async def failing_open(config: object) -> _FakeSession:
        del config
        raise RuntimeError("open failed")

    monkeypatch.setattr(main_module, "open_session", failing_open)
    with pytest.raises(RuntimeError, match="open failed"):
        await main_module._serve(  # pyright: ignore[reportPrivateUsage]
            _config(),
            None,
        )


def test_main_returns_controlled_configuration_and_runtime_codes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Invalid config returns 2; interruptions and runtime failures return 0/1."""
    missing = tmp_path / "missing.yaml"
    assert main_module.main(["--config", str(missing)]) == 2
    assert "task control configuration error" in capsys.readouterr().err

    config_path = tmp_path / "valid.yaml"
    config_path.write_text(
        "router: {endpoint: tcp/127.0.0.1:7447}\ntask_control: {max_tasks: 1, result_timeout: 1}\n",
        encoding="utf-8",
    )

    async def interrupted(config: TaskControlConfig, ready_file: Path | None) -> None:
        del config, ready_file
        raise KeyboardInterrupt

    monkeypatch.setattr(main_module, "_serve", interrupted)
    assert main_module.main(["--config", str(config_path)]) == 0

    async def failed(config: TaskControlConfig, ready_file: Path | None) -> None:
        del config, ready_file
        raise RuntimeError("boom")

    monkeypatch.setattr(main_module, "_serve", failed)
    assert main_module.main(["--config", str(config_path)]) == 1
    assert "task control failed: RuntimeError: boom" in capsys.readouterr().err

    async def succeeded(config: TaskControlConfig, ready_file: Path | None) -> None:
        del config, ready_file

    monkeypatch.setattr(main_module, "_serve", succeeded)
    assert main_module.main(["--config", str(config_path)]) == 0


def test_module_entrypoint_exits_with_configuration_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Running the module entrypoint delegates to main and preserves its exit code."""
    missing = tmp_path / "missing.yaml"
    monkeypatch.setattr(
        sys,
        "argv",
        ["python -m task_control", "--config", str(missing)],
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        with pytest.raises(SystemExit) as exited:
            runpy.run_module("task_control", run_name="__main__")
    assert exited.value.code == 2
