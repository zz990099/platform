"""Managed Python processes for isolated client and server fixtures."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Literal, cast

ROOT = Path(__file__).resolve().parents[2]
PROCESS_WORKER = Path(__file__).with_name("process_worker.py")

ProcessRole = Literal["client", "server"]


def _read_log(path: Path) -> str:
    """Return captured process output for actionable failure messages."""
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8", errors="replace")


def _read_ready_signal(
    path: Path,
    *,
    expected_role: ProcessRole,
    expected_uid: str,
    expected_pid: int,
) -> None:
    """Validate the child's explicit readiness payload."""
    raw_payload: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw_payload, dict):
        raise RuntimeError("process readiness payload must be a JSON object")
    payload = cast(dict[str, object], raw_payload)
    if (
        payload.get("role") != expected_role
        or payload.get("uid") != expected_uid
        or payload.get("pid") != expected_pid
    ):
        raise RuntimeError(f"unexpected process readiness payload: {payload!r}")


def _wait_for_ready_signal(
    path: Path,
    *,
    process: subprocess.Popen[bytes],
    log_path: Path,
    expected_role: ProcessRole,
    expected_uid: str,
    timeout_s: float,
) -> None:
    """Wait for the child to declare its endpoint ready or report early failure."""
    deadline = time.monotonic() + timeout_s
    while not path.is_file():
        if process.poll() is not None:
            raise RuntimeError(
                f"{expected_role} process exited early with status {process.returncode}:\n"
                f"{_read_log(log_path)}"
            )
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"{expected_role} process did not become ready within {timeout_s}s:\n"
                f"{_read_log(log_path)}"
            )
        time.sleep(0.02)

    _read_ready_signal(
        path,
        expected_role=expected_role,
        expected_uid=expected_uid,
        expected_pid=process.pid,
    )


def _force_stop(process: subprocess.Popen[bytes], timeout_s: float = 5.0) -> None:
    """Terminate a process without masking an earlier fixture failure."""
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=timeout_s)


@dataclass
class ManagedProcess:
    """A child endpoint process owned by one pytest fixture instance."""

    role: ProcessRole
    uid: str
    process: subprocess.Popen[bytes]
    log_path: Path
    received_path: Path
    _log_handle: BinaryIO
    _temp_dir: tempfile.TemporaryDirectory[str]

    @property
    def pid(self) -> int:
        """Return the operating-system process identifier."""
        return self.process.pid

    @property
    def returncode(self) -> int | None:
        """Return the process exit status, or None while it is running."""
        return self.process.poll()

    def is_running(self) -> bool:
        """Return whether this process is still alive."""
        return self.process.poll() is None

    def read_log(self) -> str:
        """Return captured output for test diagnostics."""
        return _read_log(self.log_path)

    def wait_for_received(self, timeout_s: float = 5.0) -> bytes:
        """Wait for the client subscriber to record one received payload."""
        deadline = time.monotonic() + timeout_s
        while not self.received_path.is_file():
            if self.process.poll() is not None:
                raise RuntimeError(
                    f"{self.role} process exited early with status {self.returncode}:\n"
                    f"{self.read_log()}"
                )
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"{self.role} process did not receive data within {timeout_s}s:\n"
                    f"{self.read_log()}"
                )
            time.sleep(0.02)
        return self.received_path.read_bytes()

    def stop(self, timeout_s: float = 5.0) -> None:
        """Gracefully terminate the process and require a zero exit status."""
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=timeout_s)
                raise RuntimeError(
                    f"{self.role} process {self.pid} ignored SIGTERM:\n{self.read_log()}"
                ) from None

        if self.process.returncode != 0:
            raise RuntimeError(
                f"{self.role} process {self.pid} exited with status "
                f"{self.process.returncode}:\n{self.read_log()}"
            )

    def cleanup_resources(self) -> None:
        """Close the log handle and delete this instance's temporary directory."""
        self._log_handle.close()
        self._temp_dir.cleanup()


def _launch_process(
    *,
    role: ProcessRole,
    endpoint: str,
    timeout_s: float,
) -> ManagedProcess:
    """Start one isolated worker and wait for its explicit readiness signal."""
    temp_dir = tempfile.TemporaryDirectory(prefix=f"cp-{role}-process-")
    temp_root = Path(temp_dir.name)
    ready_path = temp_root / "ready.json"
    received_path = temp_root / "received.bin"
    log_path = temp_root / "process.log"
    uid = f"command_platform/test/processes/{uuid.uuid4().hex}/{role}"

    log_handle = log_path.open("wb")
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    try:
        process = subprocess.Popen(
            [
                sys.executable,
                str(PROCESS_WORKER),
                "--role",
                role,
                "--endpoint",
                endpoint,
                "--uid",
                uid,
                "--ready-file",
                str(ready_path),
                "--received-file",
                str(received_path),
            ],
            cwd=ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
    except BaseException:
        log_handle.close()
        temp_dir.cleanup()
        raise

    handle = ManagedProcess(
        role=role,
        uid=uid,
        process=process,
        log_path=log_path,
        received_path=received_path,
        _log_handle=log_handle,
        _temp_dir=temp_dir,
    )
    try:
        _wait_for_ready_signal(
            ready_path,
            process=process,
            log_path=log_path,
            expected_role=role,
            expected_uid=uid,
            timeout_s=timeout_s,
        )
    except BaseException as exc:
        _force_stop(process)
        handle.cleanup_resources()
        raise exc from None
    return handle


@contextmanager
def start_process_endpoint(
    *,
    role: ProcessRole,
    endpoint: str,
    timeout_s: float = 15.0,
) -> Generator[ManagedProcess, None, None]:
    """Own one isolated client or server process until the context exits."""
    handle = _launch_process(role=role, endpoint=endpoint, timeout_s=timeout_s)
    active_error: BaseException | None = None
    try:
        yield handle
    except BaseException as exc:
        active_error = exc
        raise
    finally:
        cleanup_error: BaseException | None = None
        try:
            handle.stop()
        except BaseException as exc:
            cleanup_error = exc
        finally:
            handle.cleanup_resources()
        if cleanup_error is not None and active_error is None:
            raise cleanup_error
