"""Independent Task Control process entry point."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
from collections.abc import Sequence
from pathlib import Path

import zenoh

from command_platform_contracts.tasks.v1.bindings import TASK_CONTROL_SERVICE_BINDINGS
from command_platform_runtime import (
    PROCESS_METRICS,
    ControlDecision,
    LocalCommand,
    MetricsServer,
    SiteAdmissionGate,
    SiteAdmissionSnapshot,
    SiteControlStore,
    SiteControlWatcher,
    configure_structured_logging,
)
from command_platform_sdk import client_session_config, open_session
from task_control.config import (
    TaskControlConfig,
    TaskControlConfigError,
    load_task_control_config,
)
from task_control.server import ActiveTasksError, TaskControlServer

_LOGGER = logging.getLogger(__name__)


def _ready_payload(config: TaskControlConfig) -> dict[str, object]:
    bindings = TASK_CONTROL_SERVICE_BINDINGS
    return {
        "pid": os.getpid(),
        "router_endpoint": config.router_endpoint,
        "services": [
            bindings.submit.uid,
            bindings.get.uid,
            bindings.list.uid,
            bindings.cancel.uid,
            bindings.list_types.uid,
        ],
        "state_uid": bindings.state_uid,
    }


def _write_ready_file(path: Path, config: TaskControlConfig) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps(_ready_payload(config), sort_keys=True),
        encoding="utf-8",
    )
    temporary.replace(path)


async def _serve(
    config: TaskControlConfig,
    ready_file: Path | None,
    *,
    control_dir: Path | None = None,
    metrics_port: int | None = None,
) -> None:
    metrics_server: MetricsServer | None = None
    session: zenoh.Session | None = None
    runtime: TaskControlServer | None = None
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed: list[signal.Signals] = []
    control_task: asyncio.Task[LocalCommand | None] | None = None
    stop_task: asyncio.Task[bool] | None = None
    try:
        if metrics_port is not None:
            metrics_server = await MetricsServer.start(PROCESS_METRICS, port=metrics_port)
        site_admission: SiteAdmissionGate | None = None
        if control_dir is not None:
            site_admission = SiteAdmissionGate(enabled=True)
        session = await open_session(client_session_config(config.router_endpoint))
        if site_admission is not None or metrics_port is not None:
            runtime = await TaskControlServer.start(
                config,
                session=session,
                site_admission=site_admission,
                metrics=PROCESS_METRICS,
            )
        else:
            runtime = await TaskControlServer.start(config, session=session)
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
            installed.append(sig)
        if ready_file is not None:
            _write_ready_file(ready_file, config)
        _LOGGER.info(
            "task control ready",
            extra={"event": "process_ready", "role": "task-control"},
        )
        if control_dir is None:
            await stop.wait()
        else:
            assert site_admission is not None
            store = SiteControlStore(control_dir)
            last_confirmation: tuple[str, str | None, bool] | None = None

            def on_snapshot(snapshot: SiteAdmissionSnapshot) -> None:
                nonlocal last_confirmation
                accepting = site_admission.accepting
                key = (snapshot.state.value, snapshot.generation, accepting)
                if key == last_confirmation:
                    return
                store.write_admission_confirmation(
                    "task-control",
                    accepting=accepting,
                    snapshot=snapshot,
                )
                last_confirmation = key

            def status_factory() -> dict[str, object]:
                snapshot = site_admission.snapshot
                return {
                    "pid": os.getpid(),
                    "accepting": runtime.manager.accepting,
                    "active_tasks": runtime.active_task_count,
                    "retained_tasks": runtime.manager.retained_task_count,
                    "site_state": "UNKNOWN" if snapshot is None else snapshot.state.value,
                    "site_reason": "" if snapshot is None else snapshot.reason,
                    "closed": runtime.is_closed,
                }

            async def handle_command(command: LocalCommand) -> ControlDecision:
                if command.command == "stop_accepting":
                    runtime.stop_accepting()
                    return ControlDecision(
                        True,
                        "STOPPED_ACCEPTING",
                        {"active_tasks": runtime.active_task_count},
                    )
                if command.command != "close":
                    return ControlDecision(False, "UNSUPPORTED_COMMAND")
                try:
                    await runtime.close()
                except ActiveTasksError:
                    return ControlDecision(
                        False,
                        "ACTIVE_TASKS",
                        {"active_tasks": runtime.active_task_count},
                    )
                return ControlDecision(True, "CLOSED")

            watcher = SiteControlWatcher(
                store,
                "task-control",
                gate=site_admission,
                status_factory=status_factory,
                command_handler=handle_command,
                on_snapshot=on_snapshot,
                expected_router_endpoint=config.router_endpoint,
            )
            control_task = asyncio.create_task(watcher.run())
            stop_task = asyncio.create_task(stop.wait())
            done, _pending = await asyncio.wait(
                {control_task, stop_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if control_task in done:
                control_task.result()
    finally:
        if control_task is not None and not control_task.done():
            control_task.cancel()
            await asyncio.gather(control_task, return_exceptions=True)
        elif control_task is not None:
            await asyncio.gather(control_task, return_exceptions=True)
        if stop_task is not None:
            stop_task.cancel()
            await asyncio.gather(stop_task, return_exceptions=True)
        for sig in installed:
            loop.remove_signal_handler(sig)
        if runtime is not None:
            runtime.stop_accepting()
            while not runtime.is_closed:
                try:
                    await runtime.close()
                except ActiveTasksError:
                    await runtime.wait_until_no_active()
        if session is not None:
            session.close()  # pyright: ignore[reportUnknownMemberType]
        if metrics_server is not None:
            await metrics_server.close()


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments for the Task Control process."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--ready-file", type=Path, default=None)
    parser.add_argument("--control-dir", type=Path, default=None)
    parser.add_argument("--metrics-port", type=int, default=None)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Run Task Control until SIGINT or SIGTERM."""
    args = parse_args(argv)
    config_path: Path = args.config
    ready_file: Path | None = args.ready_file
    control_dir: Path | None = args.control_dir
    metrics_port: int | None = args.metrics_port
    if metrics_port is not None and not 0 <= metrics_port <= 65535:
        print("task control metrics port must be between 0 and 65535", file=sys.stderr)
        return 2
    try:
        config = load_task_control_config(config_path)
    except TaskControlConfigError as exc:
        print(f"task control configuration error: {exc}", file=sys.stderr)
        return 2
    configure_structured_logging("task-control")
    try:
        if control_dir is None and metrics_port is None:
            asyncio.run(_serve(config, ready_file))
        else:
            asyncio.run(
                _serve(
                    config,
                    ready_file,
                    control_dir=control_dir,
                    metrics_port=metrics_port,
                )
            )
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print(f"task control failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
