"""Independent Device Manager process entry point."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import sys
from collections.abc import Sequence
from pathlib import Path

import zenoh

from command_platform_contracts.devices.v1.bindings import DEVICE_CATALOG_SERVICE_BINDINGS
from command_platform_sdk import ActiveGoalsError, open_session
from device_manager.config import (
    DeviceManagerProcessConfig,
    load_device_manager_process_config,
)
from device_manager.errors import ConfigurationError
from device_manager.runtime import DeviceManagerRuntime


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


async def _serve(
    config: DeviceManagerProcessConfig,
    ready_file: Path | None,
) -> None:
    session = await open_session(_client_config(config.router_endpoint))
    runtime: DeviceManagerRuntime | None = None
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed: list[signal.Signals] = []
    try:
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
        await stop.wait()
    finally:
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
            session.close()  # pyright: ignore[reportUnknownMemberType]


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments for the Device Manager process."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--ready-file", type=Path, default=None)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the Device Manager until SIGINT or SIGTERM."""
    args = parse_args(argv)
    config_path: Path = args.config
    ready_file: Path | None = args.ready_file
    try:
        config = load_device_manager_process_config(config_path)
    except ConfigurationError as exc:
        print(f"device manager configuration error: {exc}", file=sys.stderr)
        return 2
    try:
        asyncio.run(_serve(config, ready_file))
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print(f"device manager failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
