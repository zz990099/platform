"""Test-only Zenoh endpoint process used by lifecycle fixtures."""

from __future__ import annotations

import argparse
import json
import os
import signal
import threading
from pathlib import Path
from types import FrameType
from typing import Literal, cast

import zenoh

ProcessRole = Literal["client", "server"]


def _atomic_write(path: Path, payload: bytes) -> None:
    """Publish a complete signal file so the parent never reads partial data."""
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_bytes(payload)
    temporary.replace(path)


def _write_ready(path: Path, *, role: ProcessRole, uid: str) -> None:
    """Write the readiness payload after endpoint declaration succeeds."""
    payload = {
        "pid": os.getpid(),
        "role": role,
        "uid": uid,
    }
    _atomic_write(path, json.dumps(payload, sort_keys=True).encode("utf-8"))


def _client_config(endpoint: str) -> zenoh.Config:
    """Build a client-only configuration for one isolated Router endpoint."""
    endpoint_json = json.dumps(endpoint)
    return zenoh.Config.from_json5(
        "{"
        'mode: "client", '
        f"connect: {{ endpoints: [{endpoint_json}] }}, "
        "scouting: { multicast: { enabled: false }, gossip: { enabled: false } }"
        "}"
    )


def _install_stop_handlers(stop_event: threading.Event) -> None:
    """Turn graceful termination requests into a clean endpoint shutdown."""

    def stop_handler(_signum: int, _frame: FrameType | None) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, stop_handler)
    signal.signal(signal.SIGINT, stop_handler)


def _run_server(
    *,
    endpoint: str,
    uid: str,
    ready_file: Path,
    stop_event: threading.Event,
) -> None:
    """Declare a queryable, signal readiness, and answer one deterministic payload."""
    pid = os.getpid()

    def on_query(query: zenoh.Query) -> None:
        with query:
            query.reply(uid, f"server:{pid}".encode())  # pyright: ignore[reportUnknownMemberType]

    session = zenoh.open(_client_config(endpoint))
    try:
        queryable = session.declare_queryable(uid, on_query)
        try:
            _write_ready(ready_file, role="server", uid=uid)
            stop_event.wait()
        finally:
            queryable.undeclare()  # pyright: ignore[reportUnknownMemberType]
    finally:
        session.close()  # pyright: ignore[reportUnknownMemberType]


def _run_client(
    *,
    endpoint: str,
    uid: str,
    ready_file: Path,
    received_file: Path,
    stop_event: threading.Event,
) -> None:
    """Declare a subscriber, signal readiness, and record one received payload."""

    def on_sample(sample: zenoh.Sample) -> None:
        _atomic_write(received_file, bytes(sample.payload))

    session = zenoh.open(_client_config(endpoint))
    try:
        subscriber = session.declare_subscriber(uid, on_sample)
        try:
            _write_ready(ready_file, role="client", uid=uid)
            stop_event.wait()
        finally:
            subscriber.undeclare()  # pyright: ignore[reportUnknownMemberType]
    finally:
        session.close()  # pyright: ignore[reportUnknownMemberType]


def parse_args() -> argparse.Namespace:
    """Parse the worker arguments supplied by the parent fixture."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--role", choices=("client", "server"), required=True)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--uid", required=True)
    parser.add_argument("--ready-file", type=Path, required=True)
    parser.add_argument("--received-file", type=Path, required=True)
    return parser.parse_args()


def main() -> int:
    """Run the requested endpoint until the parent requests a graceful stop."""
    args = parse_args()
    role = cast(ProcessRole, args.role)
    stop_event = threading.Event()
    _install_stop_handlers(stop_event)

    if role == "server":
        _run_server(
            endpoint=str(args.endpoint),
            uid=str(args.uid),
            ready_file=cast(Path, args.ready_file),
            stop_event=stop_event,
        )
    else:
        _run_client(
            endpoint=str(args.endpoint),
            uid=str(args.uid),
            ready_file=cast(Path, args.ready_file),
            received_file=cast(Path, args.received_file),
            stop_event=stop_event,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
