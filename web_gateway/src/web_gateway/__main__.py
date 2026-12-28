"""Single-worker Uvicorn process entry point for the Web Gateway."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

import uvicorn

from web_gateway.app import create_app
from web_gateway.config import GatewayConfigError, load_gateway_config


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments for the Web Gateway process."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Load and validate configuration, then run one Uvicorn worker."""
    args = parse_args(argv)
    config_path: Path = args.config
    host: str = args.host
    port: int = args.port
    try:
        config = load_gateway_config(config_path)
    except GatewayConfigError as exc:
        print(f"web gateway configuration error: {exc}", file=sys.stderr)
        return 2
    if not 1 <= port <= 65535:
        print("web gateway port must be between 1 and 65535", file=sys.stderr)
        return 2
    app = create_app(config)
    try:
        uvicorn.run(app, host=host, port=port, log_level="info")
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
