"""Single-worker Uvicorn process entry point for the Web Gateway."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

import uvicorn

from command_platform_runtime import (
    PROCESS_METRICS,
    SiteControlStore,
    configure_structured_logging,
)
from web_gateway.app import create_app
from web_gateway.config import GatewayConfigError, load_gateway_config

_LOGGER = logging.getLogger(__name__)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments for the Web Gateway process."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--control-dir", type=Path, default=None)
    parser.add_argument("--metrics-port", type=int, default=None)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Load and validate configuration, then run one Uvicorn worker."""
    args = parse_args(argv)
    config_path: Path = args.config
    host: str = args.host
    port: int = args.port
    control_dir: Path | None = args.control_dir
    metrics_port: int | None = args.metrics_port
    try:
        config = load_gateway_config(config_path)
    except GatewayConfigError as exc:
        print(f"web gateway configuration error: {exc}", file=sys.stderr)
        return 2
    if not 1 <= port <= 65535:
        print("web gateway port must be between 1 and 65535", file=sys.stderr)
        return 2
    if metrics_port is not None and not 0 <= metrics_port <= 65535:
        print("web gateway metrics port must be between 0 and 65535", file=sys.stderr)
        return 2
    configure_structured_logging("web-gateway")
    if control_dir is not None:
        servers: list[uvicorn.Server] = []

        def request_shutdown() -> None:
            if servers:
                servers[0].should_exit = True

        app = create_app(
            config,
            site_control=SiteControlStore(control_dir),
            metrics=PROCESS_METRICS,
            metrics_port=metrics_port,
            on_control_shutdown=request_shutdown,
        )

        async def serve_controlled() -> None:
            server = uvicorn.Server(
                uvicorn.Config(
                    app=app,
                    host=host,
                    port=port,
                    log_level="info",
                )
            )
            servers.append(server)
            await server.serve()

        try:
            asyncio.run(serve_controlled())
        except KeyboardInterrupt:
            return 0
        _LOGGER.info(
            "web gateway stopped",
            extra={"event": "process_stopped", "role": "web-gateway"},
        )
        return 0

    app = create_app(
        config,
        metrics=PROCESS_METRICS if metrics_port is not None else None,
        metrics_port=metrics_port,
    )
    try:
        uvicorn.run(app, host=host, port=port, log_level="info")
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
