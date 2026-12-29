"""Independent Device Manager process entry point."""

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
from typing import Protocol

import zenoh

from command_platform_contracts.devices.v1.bindings import DEVICE_CATALOG_SERVICE_BINDINGS
from command_platform_runtime import (
    PROCESS_METRICS,
    ControlDecision,
    LocalCommand,
    MetricsServer,
    SiteControlStore,
    SiteControlWatcher,
    configure_structured_logging,
)
from command_platform_sdk import ActiveGoalsError, client_session_config, open_session
from device_manager.config import (
    DeviceManagerProcessConfig,
    load_device_manager_process_config,
)
from device_manager.errors import ConfigurationError
from device_manager.runtime import DeviceManagerRuntime

_LOGGER = logging.getLogger(__name__)


class _ControlRuntimeLike(Protocol):
    """Runtime surface checked before a formal-site close command is acknowledged."""

    @property
    def active_goal_counts(self) -> dict[str, int]: ...

    @property
    def pending_claim_count(self) -> int: ...

    def stop_accepting_goals(self) -> None: ...

    async def close(self) -> None: ...


def _ready_payload(config: DeviceManagerProcessConfig) -> dict[str, object]:
    bindings = DEVICE_CATALOG_SERVICE_BINDINGS
    return {
        "pid": os.getpid(),
        "site_id": config.site_id,
        "router_endpoint": config.router_endpoint,
        "services": [bindings.list.uid, bindings.get.uid],
        "state_uid": bindings.state_uid,
    }


def _write_ready_file(path: Path, config: DeviceManagerProcessConfig) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps(_ready_payload(config), sort_keys=True),
        encoding="utf-8",
    )
    temporary.replace(path)


async def _handle_control_command(
    runtime: _ControlRuntimeLike,
    command: LocalCommand,
) -> ControlDecision:
    """Apply one formal-site command with pending cleanup checks before close."""
    if command.command == "stop_accepting":
        runtime.stop_accepting_goals()
        return ControlDecision(
            True,
            "STOPPED_ACCEPTING",
            {
                "active_goals": runtime.active_goal_counts,
                "pending_claims": runtime.pending_claim_count,
            },
        )
    if command.command != "close":
        return ControlDecision(False, "UNSUPPORTED_COMMAND")
    runtime.stop_accepting_goals()
    active_goals = runtime.active_goal_counts
    pending_claims = runtime.pending_claim_count
    if active_goals:
        return ControlDecision(
            False,
            "ACTIVE_GOALS",
            {
                "active_goals": active_goals,
                "pending_claims": pending_claims,
            },
        )
    if pending_claims:
        return ControlDecision(
            False,
            "PENDING_CLAIMS",
            {"pending_claims": pending_claims},
        )
    await runtime.close()
    return ControlDecision(True, "CLOSED")


async def _serve(
    config: DeviceManagerProcessConfig,
    ready_file: Path | None,
    *,
    control_dir: Path | None = None,
    metrics_port: int | None = None,
) -> None:
    metrics_server: MetricsServer | None = None
    session: zenoh.Session | None = None
    runtime: DeviceManagerRuntime | None = None
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed: list[signal.Signals] = []
    control_task: asyncio.Task[LocalCommand | None] | None = None
    stop_task: asyncio.Task[bool] | None = None
    try:
        if metrics_port is not None:
            metrics_server = await MetricsServer.start(PROCESS_METRICS, port=metrics_port)
        session = await open_session(client_session_config(config.router_endpoint))
        runtime = await DeviceManagerRuntime.start(
            config.manager,
            session=session,
            site_id=config.site_id,
        )
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
            installed.append(sig)
        if ready_file is not None:
            _write_ready_file(ready_file, config)
        _LOGGER.info(
            "device manager ready",
            extra={"event": "process_ready", "role": "device-manager"},
        )
        if control_dir is None:
            await stop.wait()
        else:
            store = SiteControlStore(control_dir)

            def status_factory() -> dict[str, object]:
                return {
                    "pid": os.getpid(),
                    "accepting_goals": runtime.accepting_goals,
                    "active_goals": runtime.active_goal_counts,
                    "pending_claims": runtime.pending_claim_count,
                    "devices": len(runtime.index.devices),
                    "closed": runtime.is_closed,
                }

            watcher = SiteControlWatcher(
                store,
                "device-manager",
                status_factory=status_factory,
                command_handler=lambda command: _handle_control_command(runtime, command),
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
        try:
            if runtime is not None:
                while not runtime.is_closed:
                    try:
                        await runtime.close()
                    except ActiveGoalsError:
                        await asyncio.sleep(0.05)
        finally:
            if session is not None:
                session.close()  # pyright: ignore[reportUnknownMemberType]
            if metrics_server is not None:
                await metrics_server.close()


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments for the Device Manager process."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--ready-file", type=Path, default=None)
    parser.add_argument("--control-dir", type=Path, default=None)
    parser.add_argument("--metrics-port", type=int, default=None)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the Device Manager until SIGINT or SIGTERM."""
    args = parse_args(argv)
    config_path: Path = args.config
    ready_file: Path | None = args.ready_file
    control_dir: Path | None = args.control_dir
    metrics_port: int | None = args.metrics_port
    if metrics_port is not None and not 0 <= metrics_port <= 65535:
        print("device manager metrics port must be between 0 and 65535", file=sys.stderr)
        return 2
    try:
        config = load_device_manager_process_config(config_path)
    except ConfigurationError as exc:
        print(f"device manager configuration error: {exc}", file=sys.stderr)
        return 2
    configure_structured_logging("device-manager")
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
        print(f"device manager failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
