#!/usr/bin/env python3
"""Verify a Zenoh 1.10.2 router with a real client-to-client round trip."""

from __future__ import annotations

import argparse
import os
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import zenoh

PAYLOAD = b"router-ok"
TOPIC_PREFIX = "command_platform/router-check"


def reserve_loopback_port() -> int:
    """Reserve a temporary loopback port for an isolated router process."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_for_listener(host: str, port: int, timeout_s: float) -> None:
    """Wait until a TCP listener accepts connections or the deadline expires."""
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            with socket.create_connection((host, port), timeout=0.25):
                return
        except OSError:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"router did not listen on {host}:{port}") from None
            time.sleep(0.05)


def client_config(endpoint: str) -> zenoh.Config:
    """Build a client-only configuration that connects directly to one endpoint."""
    return zenoh.Config.from_json5(
        "{"
        'mode: "client", '
        f'connect: {{ endpoints: ["{endpoint}"] }}, '
        "scouting: { multicast: { enabled: false }, gossip: { enabled: false } }"
        "}"
    )


def verify_exchange(endpoint: str, timeout_s: float) -> None:
    """Send one value between two client sessions through a router."""
    config = client_config(endpoint)
    subscriber_session = zenoh.open(config)
    publisher_session = zenoh.open(config)
    received: list[bytes] = []
    ready = threading.Event()
    topic = f"{TOPIC_PREFIX}/{os.getpid()}-{time.monotonic_ns()}"

    def on_sample(sample: zenoh.Sample) -> None:
        received.append(bytes(sample.payload))
        ready.set()

    subscriber = subscriber_session.declare_subscriber(topic, on_sample)
    try:
        deadline = time.monotonic() + timeout_s
        attempts = 0
        while not ready.is_set() and time.monotonic() < deadline:
            attempts += 1
            publisher_session.put(topic, PAYLOAD)  # pyright: ignore[reportUnknownMemberType]
            ready.wait(min(0.1, max(0.0, deadline - time.monotonic())))
        if not ready.is_set():
            raise RuntimeError(
                f"router did not deliver a client-to-client sample through {endpoint}"
            )
        if PAYLOAD not in received:
            raise RuntimeError(f"unexpected payloads: {received!r}")
        print(
            f"Router runtime check passed: endpoint={endpoint} "
            f"payload={PAYLOAD!r} attempts={attempts}"
        )
    finally:
        subscriber.undeclare()  # pyright: ignore[reportUnknownMemberType]
        publisher_session.close()  # pyright: ignore[reportUnknownMemberType]
        subscriber_session.close()  # pyright: ignore[reportUnknownMemberType]


def verify_binary(binary: Path, config_path: Path, timeout_s: float) -> None:
    """Start an isolated router from a temporary config and verify its data path."""
    if not binary.is_file():
        raise SystemExit(f"router binary does not exist: {binary}")
    if not config_path.is_file():
        raise SystemExit(f"router config does not exist: {config_path}")

    port = reserve_loopback_port()
    endpoint = f"tcp/127.0.0.1:{port}"
    source = config_path.read_text(encoding="utf-8")
    rendered = source.replace("tcp/0.0.0.0:7447", endpoint)
    if rendered == source:
        raise SystemExit("router config does not contain the expected listen endpoint")

    with tempfile.TemporaryDirectory(prefix="cp-router-runtime-") as temp_dir:
        temp_root = Path(temp_dir)
        temp_config = temp_root / "router.json5"
        log_path = temp_root / "zenohd.log"
        temp_config.write_text(rendered, encoding="utf-8")

        with log_path.open("wb") as log_handle:
            process = subprocess.Popen(
                [str(binary), "--config", str(temp_config)],
                stdout=log_handle,
                stderr=subprocess.STDOUT,
            )
            try:
                deadline = time.monotonic() + timeout_s
                while True:
                    if process.poll() is not None:
                        log_text = log_path.read_text(encoding="utf-8", errors="replace")
                        raise RuntimeError(
                            f"router exited early with {process.returncode}:\n{log_text}"
                        )
                    try:
                        wait_for_listener("127.0.0.1", port, min(0.25, timeout_s))
                        break
                    except RuntimeError:
                        if time.monotonic() >= deadline:
                            raise
                verify_exchange(endpoint, timeout_s)
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)


def parse_args() -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument(
        "--binary",
        type=Path,
        help="Path to an installed zenohd executable to start and verify",
    )
    target.add_argument(
        "--endpoint",
        help="Already-running router endpoint, for example tcp/127.0.0.1:17447",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("infra/router/router.json5"),
        help="Router config used with --binary",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=10.0,
        help="Overall startup and message timeout in seconds",
    )
    return parser.parse_args()


def main() -> int:
    """Run the selected router verification mode."""
    args = parse_args()
    if args.timeout <= 0:
        raise SystemExit("--timeout must be positive")
    if args.binary is not None:
        verify_binary(args.binary.resolve(), args.config.resolve(), args.timeout)
    else:
        verify_exchange(str(args.endpoint), args.timeout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
