#!/usr/bin/env python3
"""Bounded TCP or mTLS readiness wait followed by direct process exec."""

from __future__ import annotations

import argparse
import os
import socket
import ssl
import sys
import time
from collections.abc import Sequence
from pathlib import Path


def _ssl_context(
    *,
    ca: Path,
    certificate: Path,
    private_key: Path,
) -> ssl.SSLContext:
    for path, label in (
        (ca, "CA certificate"),
        (certificate, "client certificate"),
        (private_key, "client private key"),
    ):
        if not path.is_file():
            raise ValueError(f"{label} does not exist: {path}")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_verify_locations(cafile=str(ca))
    context.load_cert_chain(certfile=str(certificate), keyfile=str(private_key))
    return context


def _probe_once(
    host: str,
    port: int,
    *,
    timeout: float,
    context: ssl.SSLContext | None,
) -> None:
    with socket.create_connection((host, port), timeout=timeout) as raw:
        if context is None:
            return
        with context.wrap_socket(raw, server_hostname=host) as secure:
            secure.settimeout(timeout)
            secure.do_handshake()


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tls-ca", type=Path)
    parser.add_argument("--tls-cert", type=Path)
    parser.add_argument("--tls-key", type=Path)
    parser.add_argument("host")
    parser.add_argument("port", type=int)
    parser.add_argument("timeout_s", type=int)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Wait until the endpoint is ready, then exec the requested application."""
    args = _parse_args(argv)
    host: str = args.host
    port: int = args.port
    timeout_s: int = args.timeout_s
    command: list[str] = list(args.command)
    tls_values = (args.tls_ca, args.tls_cert, args.tls_key)
    tls_enabled = any(value is not None for value in tls_values)
    if tls_enabled and not all(value is not None for value in tls_values):
        print(
            "wait-for-port: --tls-ca, --tls-cert and --tls-key must be set together",
            file=sys.stderr,
        )
        return 2
    if not host.strip() or not 1 <= port <= 65535 or timeout_s < 0 or not command:
        print(
            "usage: wait-for-port [--tls-ca CA --tls-cert CERT --tls-key KEY] "
            "HOST PORT TIMEOUT_SECONDS COMMAND [ARG ...]",
            file=sys.stderr,
        )
        return 2

    context: ssl.SSLContext | None = None
    if tls_enabled:
        try:
            context = _ssl_context(
                ca=args.tls_ca,
                certificate=args.tls_cert,
                private_key=args.tls_key,
            )
        except (OSError, ssl.SSLError, ValueError) as exc:
            print(f"wait-for-port: TLS configuration failed: {exc}", file=sys.stderr)
            return 2

    deadline = time.monotonic() + timeout_s
    last_error = "no connection attempt completed"
    while True:
        remaining = deadline - time.monotonic()
        if remaining < 0.0:
            break
        probe_timeout = min(1.0, max(0.05, remaining))
        try:
            _probe_once(host, port, timeout=probe_timeout, context=context)
        except (OSError, ssl.SSLError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                break
            time.sleep(min(0.05, remaining))
            continue
        os.execvp(command[0], command)

    print(
        f"wait-for-port: {host}:{port} was not ready within {timeout_s}s ({last_error})",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
