"""Independent Resource Manager process entry point."""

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

from command_platform_contracts.resources.v1.bindings import RESOURCE_SERVICE_BINDINGS
from command_platform_sdk import open_session
from resource_manager.config import (
    ResourceManagerConfig,
    ResourceManagerConfigError,
    load_resource_manager_config,
)
from resource_manager.server import ResourceManagerRuntime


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


async def _serve(config: ResourceManagerConfig, ready_file: Path | None) -> None:
    session = await open_session(_client_config(config.router_endpoint))
    runtime: ResourceManagerRuntime | None = None
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed: list[signal.Signals] = []
    try:
        runtime = await ResourceManagerRuntime.start(config, session=session)
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
            installed.append(sig)
        if ready_file is not None:
            _write_ready_file(ready_file, config)
        await stop.wait()
    finally:
        for sig in installed:
            loop.remove_signal_handler(sig)
        if runtime is not None:
            await runtime.close()
        session.close()  # pyright: ignore[reportUnknownMemberType]


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments for the Resource Manager process."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--ready-file", type=Path, default=None)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the Resource Manager until SIGINT or SIGTERM."""
    args = parse_args(argv)
    config_path: Path = args.config
    ready_file: Path | None = args.ready_file
    try:
        config = load_resource_manager_config(config_path)
    except ResourceManagerConfigError as exc:
        print(f"resource manager configuration error: {exc}", file=sys.stderr)
        return 2
    try:
        asyncio.run(_serve(config, ready_file))
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print(f"resource manager failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
