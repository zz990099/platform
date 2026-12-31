"""Independent Resource Manager process entry point."""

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

from command_platform_contracts.resources.v1.bindings import RESOURCE_SERVICE_BINDINGS
from command_platform_runtime import (
    PROCESS_METRICS,
    ControlDecision,
    LocalCommand,
    MetricsServer,
    SiteControlStore,
    SiteControlWatcher,
    configure_structured_logging,
)
from command_platform_sdk import client_session_config, open_session
from resource_manager.config import (
    ResourceManagerConfig,
    ResourceManagerConfigError,
    load_resource_manager_config,
)
from resource_manager.server import ResourceManagerRuntime

_LOGGER = logging.getLogger(__name__)


def _ready_payload(config: ResourceManagerConfig) -> dict[str, object]:
    bindings = RESOURCE_SERVICE_BINDINGS
    return {
        "pid": os.getpid(),
        "site_id": config.site_id,
        "router_endpoint": config.router_endpoint,
        "services": [
            bindings.acquire.uid,
            bindings.release.uid,
            bindings.withdraw.uid,
            bindings.get.uid,
            bindings.get_claim.uid,
        ],
    }


def _write_ready_file(path: Path, config: ResourceManagerConfig) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps(_ready_payload(config), sort_keys=True),
        encoding="utf-8",
    )
    temporary.replace(path)


async def _serve(
    config: ResourceManagerConfig,
    ready_file: Path | None,
    *,
    control_dir: Path | None = None,
    metrics_port: int | None = None,
) -> None:
    metrics_server: MetricsServer | None = None
    session: zenoh.Session | None = None
    runtime: ResourceManagerRuntime | None = None
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed: list[signal.Signals] = []
    control_task: asyncio.Task[LocalCommand | None] | None = None
    stop_task: asyncio.Task[bool] | None = None
    try:
        if metrics_port is not None:
            metrics_server = await MetricsServer.start(PROCESS_METRICS, port=metrics_port)
        session = await open_session(client_session_config(config.router_endpoint))
        runtime = await ResourceManagerRuntime.start(config, session=session)
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
            installed.append(sig)
        if ready_file is not None:
            _write_ready_file(ready_file, config)
        _LOGGER.info(
            "resource manager ready",
            extra={"event": "process_ready", "role": "resource-manager"},
        )
        if control_dir is None:
            await stop.wait()
        else:
            store = SiteControlStore(control_dir)

            def status_factory() -> dict[str, object]:
                snapshots = runtime.store.active_snapshot()
                return {
                    "pid": os.getpid(),
                    "active_resources": len(snapshots),
                    "active_claims": sum(item.ref_count for item in snapshots),
                    "closed": runtime.is_closed,
                }

            async def handle_command(command: LocalCommand) -> ControlDecision:
                if command.command != "close":
                    return ControlDecision(False, "UNSUPPORTED_COMMAND")
                snapshots = runtime.store.active_snapshot()
                active_claims = sum(item.ref_count for item in snapshots)
                if snapshots or active_claims:
                    return ControlDecision(
                        False,
                        "ACTIVE_CLAIMS",
                        {
                            "active_resources": len(snapshots),
                            "active_claims": active_claims,
                        },
                    )
                await runtime.close()
                return ControlDecision(True, "CLOSED")

            watcher = SiteControlWatcher(
                store,
                "resource-manager",
                status_factory=status_factory,
                command_handler=handle_command,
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
        else:
            if control_task is not None:
                await asyncio.gather(control_task, return_exceptions=True)
        if stop_task is not None:
            stop_task.cancel()
            await asyncio.gather(stop_task, return_exceptions=True)
        for sig in installed:
            loop.remove_signal_handler(sig)
        if runtime is not None:
            await runtime.close()
        if session is not None:
            session.close()  # pyright: ignore[reportUnknownMemberType]
        if metrics_server is not None:
            await metrics_server.close()


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments for the Resource Manager process."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--ready-file", type=Path, default=None)
    parser.add_argument("--control-dir", type=Path, default=None)
    parser.add_argument("--metrics-port", type=int, default=None)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the Resource Manager until SIGINT or SIGTERM."""
    args = parse_args(argv)
    config_path: Path = args.config
    ready_file: Path | None = args.ready_file
    control_dir: Path | None = args.control_dir
    metrics_port: int | None = args.metrics_port
    if metrics_port is not None and not 0 <= metrics_port <= 65535:
        print("resource manager metrics port must be between 0 and 65535", file=sys.stderr)
        return 2
    try:
        config = load_resource_manager_config(config_path)
    except ResourceManagerConfigError as exc:
        print(f"resource manager configuration error: {exc}", file=sys.stderr)
        return 2
    configure_structured_logging("resource-manager")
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
        print(f"resource manager failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
