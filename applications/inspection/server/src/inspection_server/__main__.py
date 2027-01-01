"""Command-line entry point for the standalone inspection example server."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
from pathlib import Path
from typing import cast

from command_platform_sdk import Node, client_session_config, open_session
from inspection_server.config import InspectionServerSettings, load_settings
from inspection_server.server import InspectionServer


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the Router endpoint and optional external settings path."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", required=True, help="Zenoh Router endpoint")
    parser.add_argument("--config", type=Path, default=None, help="Optional JSON settings file")
    parser.add_argument(
        "--xml",
        type=Path,
        default=None,
        help="Optional default absolute behavior-tree XML path",
    )
    parser.add_argument(
        "--ready-file",
        type=Path,
        default=None,
        help="Optional readiness marker written after the root Action endpoint is registered",
    )
    return parser.parse_args(argv)


def _write_ready_file(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "action_uid": "inspection/execute",
        "pid": os.getpid(),
        "role": "inspection_server",
    }
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps(payload, sort_keys=True, separators=(",", ":")),
        encoding="utf-8",
    )
    temporary.replace(path)


async def serve(
    *,
    endpoint: str,
    settings: InspectionServerSettings,
    ready_file: Path | None,
    default_xml: Path | None = None,
) -> None:
    """Run the inspection server until SIGINT or SIGTERM."""
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed: list[signal.Signals] = []
    session = await open_session(client_session_config(endpoint))
    try:
        async with Node("inspection-server", session) as node:
            server = InspectionServer(node, settings, default_xml=default_xml)
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(sig, stop.set)
                installed.append(sig)
            if ready_file is not None:
                _write_ready_file(ready_file)
            await stop.wait()
            await server.close()
    finally:
        for sig in installed:
            loop.remove_signal_handler(sig)
        if not session.is_closed():  # pyright: ignore[reportUnknownMemberType]
            session.close()  # pyright: ignore[reportUnknownMemberType]


def main(argv: list[str] | None = None) -> int:
    """Run the inspection example server from a command line."""
    args = parse_args(argv)
    endpoint = cast(str, args.endpoint)
    config_path = cast(Path | None, args.config)
    ready_file = cast(Path | None, args.ready_file)
    default_xml = cast(Path | None, args.xml)
    settings = load_settings(config_path)
    asyncio.run(
        serve(
            endpoint=endpoint,
            settings=settings,
            ready_file=ready_file,
            default_xml=default_xml,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
