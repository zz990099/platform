"""Local admission markers and process-control files for one deployed Mock site."""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import math
import os
import re
import stat
import time
from collections.abc import Awaitable, Callable, Generator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import cast
from uuid import uuid4

SITE_CONTROL_VERSION = 1
READY_FILE = "ready.json"
DRAINING_FILE = "draining.json"
FAULT_FILE = "fault.json"
STATUS_FILE = "status.json"
ADMISSION_FILE = "admission.json"
COMMAND_FILE = "command.json"
COMMAND_RESULT_FILE = "command-result.json"

_ROLE_PATTERN = re.compile(r"^[a-z][a-z0-9-]*$")
_DEFAULT_POLL_INTERVAL_S = 0.1
_MAX_DETAIL_LENGTH = 1024

_LOGGER = logging.getLogger(__name__)


class SiteControlError(RuntimeError):
    """Raised when a local site-control record is invalid or unavailable."""


class SiteDrainingError(SiteControlError):
    """Raised when a fault must not be recorded during an orderly stop."""


class SiteState(StrEnum):
    """Effective admission state with fault taking precedence over draining and ready."""

    READY = "READY"
    NOT_READY = "NOT_READY"
    DRAINING = "DRAINING"
    FAULT = "FAULT"


@dataclass(frozen=True, slots=True)
class SiteAdmissionSnapshot:
    """One immutable observation of the local admission markers."""

    state: SiteState
    reason: str
    generation: str | None
    ready_until: float | None
    observed_at: float

    def accepting_at(self, now: float) -> bool:
        """Return whether a new intent may be admitted at one monotonic instant."""
        return (
            self.state is SiteState.READY
            and self.ready_until is not None
            and math.isfinite(now)
            and now < self.ready_until
        )


class SiteAdmissionGate:
    """Event-loop-owned admission snapshot checked synchronously by service paths."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not callable(clock):
            raise TypeError("clock must be callable")
        self._enabled = enabled
        self._clock = clock
        now = float(clock())
        self._snapshot: SiteAdmissionSnapshot | None = (
            SiteAdmissionSnapshot(
                state=SiteState.NOT_READY,
                reason="STARTING",
                generation=None,
                ready_until=None,
                observed_at=now,
            )
            if enabled
            else None
        )

    @property
    def enabled(self) -> bool:
        """Return whether local site markers gate this process."""
        return self._enabled

    @property
    def snapshot(self) -> SiteAdmissionSnapshot | None:
        """Return the latest observed snapshot, or None for unconditioned tests."""
        return self._snapshot

    @property
    def accepting(self) -> bool:
        """Return whether new intents are admitted at the current monotonic time."""
        if not self._enabled:
            return True
        snapshot = self._snapshot
        return snapshot is not None and snapshot.accepting_at(float(self._clock()))

    def apply(self, snapshot: SiteAdmissionSnapshot) -> None:
        """Publish one snapshot on the owning event loop."""
        if self._enabled:
            self._snapshot = snapshot


@dataclass(frozen=True, slots=True)
class LocalCommand:
    """One idempotent command addressed to one service's runtime directory."""

    request_id: str
    command: str
    requested_at_monotonic: float


@dataclass(frozen=True, slots=True)
class ControlDecision:
    """Result returned by a service-owned command handler."""

    accepted: bool
    reason: str = ""
    details: Mapping[str, object] = field(default_factory=dict[str, object])


def require_role_name(role: str) -> str:
    """Validate a fixed runtime directory name."""
    if not _ROLE_PATTERN.fullmatch(role):
        raise ValueError("role must match ^[a-z][a-z0-9-]*$")
    return role


def _require_finite(value: object, *, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{label} must be a finite number")
    return result


def _require_positive_finite(value: object, *, label: str) -> float:
    result = _require_finite(value, label=label)
    if result <= 0.0:
        raise ValueError(f"{label} must be a positive finite number")
    return result


def _require_non_blank(value: object, *, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value


def _json_object(raw: object) -> dict[str, object] | None:
    if not isinstance(raw, Mapping):
        return None
    mapping = cast(Mapping[object, object], raw)
    result: dict[str, object] = {}
    for key, value in mapping.items():
        if not isinstance(key, str):
            return None
        result[key] = value
    return result


def _read_json_object(path: Path) -> tuple[bool, dict[str, object] | None]:
    """Return presence and a regular-file JSON object without following symlinks."""
    try:
        result = path.lstat()
    except FileNotFoundError:
        return False, None
    except OSError:
        return True, None
    if not stat.S_ISREG(result.st_mode):
        return True, None
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return True, None
    return True, _json_object(raw)


def _write_json_atomic(path: Path, payload: Mapping[str, object]) -> None:
    rendered = json.dumps(dict(payload), allow_nan=False, ensure_ascii=False, sort_keys=True) + "\n"
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid4().hex}.tmp")
    descriptor: int | None = None
    try:
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o644,
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            descriptor = None
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if descriptor is not None:
            os.close(descriptor)
        with suppress(FileNotFoundError):
            temporary.unlink()


def _write_json_once(path: Path, payload: Mapping[str, object]) -> bool:
    """Atomically create path once; return False when it already existed."""
    rendered = json.dumps(dict(payload), allow_nan=False, ensure_ascii=False, sort_keys=True) + "\n"
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid4().hex}.tmp")
    descriptor: int | None = None
    try:
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o644,
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            descriptor = None
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            return False
        return True
    finally:
        if descriptor is not None:
            os.close(descriptor)
        with suppress(FileNotFoundError):
            temporary.unlink()


def _parse_generation(payload: Mapping[str, object]) -> str | None:
    generation = payload.get("generation")
    return generation if isinstance(generation, str) and generation.strip() else None


class SiteControlStore:
    """Own the atomic file convention under one ephemeral runtime root."""

    def __init__(self, control_root: Path | str) -> None:
        self._root = Path(control_root)
        self._site_dir = self._root / "site"

    @property
    def root(self) -> Path:
        """Return the shared ephemeral runtime root."""
        return self._root

    @property
    def site_dir(self) -> Path:
        """Return the root-owned shared site marker directory."""
        return self._site_dir

    def role_dir(self, role: str) -> Path:
        """Return one role-owned directory under the runtime root."""
        return self._root / require_role_name(role)

    @contextmanager
    def _lock(self) -> Generator[None]:
        lock_path = self._site_dir / ".site-control.lock"
        descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)

    def snapshot(
        self,
        *,
        now: float | None = None,
        expected_site_id: str | None = None,
        expected_router_endpoint: str | None = None,
    ) -> SiteAdmissionSnapshot:
        """Read markers with fault > draining > ready priority and fail closed."""
        observed_at = time.monotonic() if now is None else _require_finite(now, label="now")
        fault_exists, fault = _read_json_object(self._site_dir / FAULT_FILE)
        if fault_exists:
            generation = None if fault is None else _parse_generation(fault)
            reason = (
                "FAULT_RECORDED"
                if (
                    fault is not None
                    and fault.get("version") == SITE_CONTROL_VERSION
                    and generation is not None
                )
                else "FAULT_MARKER_INVALID"
            )
            return SiteAdmissionSnapshot(
                state=SiteState.FAULT,
                reason=reason,
                generation=generation,
                ready_until=None,
                observed_at=observed_at,
            )

        draining_exists, draining = _read_json_object(self._site_dir / DRAINING_FILE)
        if draining_exists:
            generation = None if draining is None else _parse_generation(draining)
            reason = (
                "NORMAL_STOP"
                if (
                    draining is not None
                    and draining.get("version") == SITE_CONTROL_VERSION
                    and generation is not None
                )
                else "DRAINING_MARKER_INVALID"
            )
            return SiteAdmissionSnapshot(
                state=SiteState.DRAINING,
                reason=reason,
                generation=generation,
                ready_until=None,
                observed_at=observed_at,
            )

        ready_exists, ready = _read_json_object(self._site_dir / READY_FILE)
        if not ready_exists:
            return SiteAdmissionSnapshot(
                state=SiteState.NOT_READY,
                reason="READY_MISSING",
                generation=None,
                ready_until=None,
                observed_at=observed_at,
            )
        if ready is None or ready.get("version") != SITE_CONTROL_VERSION:
            return SiteAdmissionSnapshot(
                state=SiteState.NOT_READY,
                reason="READY_INVALID",
                generation=None,
                ready_until=None,
                observed_at=observed_at,
            )
        site_id = ready.get("site_id")
        endpoint = ready.get("router_endpoint")
        if expected_site_id is not None and site_id != expected_site_id:
            return SiteAdmissionSnapshot(
                state=SiteState.NOT_READY,
                reason="SITE_MISMATCH",
                generation=None,
                ready_until=None,
                observed_at=observed_at,
            )
        if expected_router_endpoint is not None and endpoint != expected_router_endpoint:
            return SiteAdmissionSnapshot(
                state=SiteState.NOT_READY,
                reason="ROUTER_MISMATCH",
                generation=None,
                ready_until=None,
                observed_at=observed_at,
            )
        raw_until = ready.get("valid_until_monotonic")
        if isinstance(raw_until, bool) or not isinstance(raw_until, (int, float)):
            return SiteAdmissionSnapshot(
                state=SiteState.NOT_READY,
                reason="READY_INVALID",
                generation=None,
                ready_until=None,
                observed_at=observed_at,
            )
        ready_until = float(raw_until)
        if not math.isfinite(ready_until) or observed_at >= ready_until:
            return SiteAdmissionSnapshot(
                state=SiteState.NOT_READY,
                reason="READY_EXPIRED",
                generation=None,
                ready_until=ready_until if math.isfinite(ready_until) else None,
                observed_at=observed_at,
            )
        return SiteAdmissionSnapshot(
            state=SiteState.READY,
            reason="READY",
            generation=None,
            ready_until=ready_until,
            observed_at=observed_at,
        )

    def write_ready(
        self,
        *,
        site_id: str,
        router_endpoint: str,
        ttl_s: float,
        programs: tuple[str, ...],
        now: float | None = None,
    ) -> dict[str, object] | None:
        """Atomically refresh readiness unless draining or fault already exists."""
        validated_site = _require_non_blank(site_id, label="site_id")
        validated_endpoint = _require_non_blank(router_endpoint, label="router_endpoint")
        validated_ttl = _require_positive_finite(ttl_s, label="ttl_s")
        observed_at = time.monotonic() if now is None else _require_finite(now, label="now")
        validated_programs = tuple(_require_non_blank(item, label="program") for item in programs)
        payload: dict[str, object] = {
            "version": SITE_CONTROL_VERSION,
            "site_id": validated_site,
            "router_endpoint": validated_endpoint,
            "programs": list(validated_programs),
            "checked_at_monotonic": observed_at,
            "valid_until_monotonic": observed_at + validated_ttl,
            "checked_by_pid": os.getpid(),
        }
        with self._lock():
            if (self._site_dir / FAULT_FILE).exists() or (self._site_dir / DRAINING_FILE).exists():
                return None
            _write_json_atomic(self._site_dir / READY_FILE, payload)
        return payload

    def begin_draining(
        self,
        *,
        reason: str = "NORMAL_STOP",
        now: float | None = None,
    ) -> dict[str, object]:
        """Create the durable draining marker once and return it on repeats."""
        observed_at = time.monotonic() if now is None else _require_finite(now, label="now")
        normalized_reason = _require_non_blank(reason, label="reason")
        payload: dict[str, object] = {
            "version": SITE_CONTROL_VERSION,
            "generation": str(uuid4()),
            "reason": normalized_reason,
            "requested_at_monotonic": observed_at,
            "requested_by_pid": os.getpid(),
        }
        with self._lock():
            created = _write_json_once(self._site_dir / DRAINING_FILE, payload)
            if created:
                return payload
            exists, existing = _read_json_object(self._site_dir / DRAINING_FILE)
            if not exists or existing is None or existing.get("version") != SITE_CONTROL_VERSION:
                raise SiteControlError("existing draining marker is invalid")
            if _parse_generation(existing) is None:
                raise SiteControlError("existing draining marker has no generation")
            return existing

    def record_fault(
        self,
        *,
        program: str,
        reason: str,
        detail: str = "",
        now: float | None = None,
    ) -> dict[str, object]:
        """Retain the first fault cause unless an orderly stop is already draining."""
        observed_at = time.monotonic() if now is None else _require_finite(now, label="now")
        validated_program = _require_non_blank(program, label="program")
        validated_reason = _require_non_blank(reason, label="reason")
        normalized_detail = detail.strip()[:_MAX_DETAIL_LENGTH]
        payload: dict[str, object] = {
            "version": SITE_CONTROL_VERSION,
            "generation": str(uuid4()),
            "program": validated_program,
            "reason": validated_reason,
            "detail": normalized_detail,
            "detected_at_monotonic": observed_at,
            "detected_by_pid": os.getpid(),
        }
        with self._lock():
            if (self._site_dir / DRAINING_FILE).exists():
                raise SiteDrainingError("normal stop is already draining the site")
            created = _write_json_once(self._site_dir / FAULT_FILE, payload)
            if created:
                return payload
            exists, existing = _read_json_object(self._site_dir / FAULT_FILE)
            if not exists or existing is None or existing.get("version") != SITE_CONTROL_VERSION:
                return {
                    "version": SITE_CONTROL_VERSION,
                    "generation": None,
                    "program": validated_program,
                    "reason": "FAULT_MARKER_INVALID",
                    "detail": "",
                    "detected_at_monotonic": observed_at,
                }
            return existing

    def read_ready(self) -> dict[str, object] | None:
        """Return the raw ready record when present and valid."""
        exists, payload = _read_json_object(self._site_dir / READY_FILE)
        if not exists or payload is None or payload.get("version") != SITE_CONTROL_VERSION:
            return None
        return payload

    def read_fault(self) -> dict[str, object] | None:
        """Return the raw fault record when present and valid."""
        exists, payload = _read_json_object(self._site_dir / FAULT_FILE)
        if not exists or payload is None or payload.get("version") != SITE_CONTROL_VERSION:
            return None
        return payload

    def read_draining(self) -> dict[str, object] | None:
        """Return the raw draining record when present and valid."""
        exists, payload = _read_json_object(self._site_dir / DRAINING_FILE)
        if not exists or payload is None or payload.get("version") != SITE_CONTROL_VERSION:
            return None
        return payload

    def write_status(self, role: str, payload: Mapping[str, object]) -> dict[str, object]:
        """Atomically replace one role's heartbeat and current counters."""
        validated_role = require_role_name(role)
        normalized = _json_object(payload)
        if normalized is None:
            raise ValueError("status payload must be a mapping")
        record: dict[str, object] = {
            **normalized,
            "version": SITE_CONTROL_VERSION,
            "role": validated_role,
            "updated_at_monotonic": time.monotonic(),
        }
        _write_json_atomic(self.role_dir(validated_role) / STATUS_FILE, record)
        return record

    def read_status(
        self,
        role: str,
        *,
        max_age_s: float | None = None,
        now: float | None = None,
    ) -> dict[str, object] | None:
        """Read one role status, optionally rejecting stale or malformed records."""
        validated_role = require_role_name(role)
        exists, payload = _read_json_object(self.role_dir(validated_role) / STATUS_FILE)
        if not exists or payload is None or payload.get("version") != SITE_CONTROL_VERSION:
            return None
        if payload.get("role") != validated_role:
            return None
        raw_updated = payload.get("updated_at_monotonic")
        if isinstance(raw_updated, bool) or not isinstance(raw_updated, (int, float)):
            return None
        updated_at = float(raw_updated)
        if not math.isfinite(updated_at):
            return None
        if max_age_s is not None:
            observed_at = time.monotonic() if now is None else _require_finite(now, label="now")
            maximum_age = _require_positive_finite(max_age_s, label="max_age_s")
            if updated_at > observed_at + 1.0 or observed_at - updated_at > maximum_age:
                return None
        return payload

    def write_admission_confirmation(
        self,
        role: str,
        *,
        accepting: bool,
        snapshot: SiteAdmissionSnapshot,
    ) -> dict[str, object]:
        """Record one event-loop-observed admission result for the current marker."""
        validated_role = require_role_name(role)
        if not isinstance(accepting, bool):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("accepting must be a boolean")
        record: dict[str, object] = {
            "version": SITE_CONTROL_VERSION,
            "role": validated_role,
            "accepting": accepting,
            "state": snapshot.state.value,
            "reason": snapshot.reason,
            "marker_generation": snapshot.generation,
            "ready_until_monotonic": snapshot.ready_until,
            "observed_at_monotonic": time.monotonic(),
            "updated_at_monotonic": time.monotonic(),
            "pid": os.getpid(),
        }
        _write_json_atomic(self.role_dir(validated_role) / ADMISSION_FILE, record)
        return record

    def read_admission_confirmation(self, role: str) -> dict[str, object] | None:
        """Read the latest event-loop admission confirmation."""
        validated_role = require_role_name(role)
        exists, payload = _read_json_object(self.role_dir(validated_role) / ADMISSION_FILE)
        if not exists or payload is None or payload.get("version") != SITE_CONTROL_VERSION:
            return None
        if payload.get("role") != validated_role or not isinstance(payload.get("accepting"), bool):
            return None
        return payload

    def write_command(
        self,
        role: str,
        command: str,
        *,
        request_id: str | None = None,
        now: float | None = None,
    ) -> LocalCommand:
        """Atomically issue one local command to a role-owned process."""
        validated_role = require_role_name(role)
        validated_command = _require_non_blank(command, label="command")
        requested_at = time.monotonic() if now is None else _require_finite(now, label="now")
        record: dict[str, object] = {
            "version": SITE_CONTROL_VERSION,
            "request_id": request_id or str(uuid4()),
            "command": validated_command,
            "requested_at_monotonic": requested_at,
        }
        parsed = _parse_command(record)
        if parsed is None:
            raise ValueError("command record is invalid")
        _write_json_atomic(self.role_dir(validated_role) / COMMAND_FILE, record)
        return parsed

    def read_command(self, role: str) -> LocalCommand | None:
        """Read one command record, rejecting malformed payloads."""
        validated_role = require_role_name(role)
        exists, payload = _read_json_object(self.role_dir(validated_role) / COMMAND_FILE)
        if not exists:
            return None
        if payload is None:
            raise SiteControlError("local command marker is invalid")
        parsed = _parse_command(payload)
        if parsed is None:
            raise SiteControlError("local command record is invalid")
        return parsed

    def write_command_result(
        self,
        role: str,
        *,
        command: LocalCommand,
        decision: ControlDecision,
    ) -> dict[str, object]:
        """Write one role-owned response for the exact command identity."""
        validated_role = require_role_name(role)
        if not isinstance(decision.accepted, bool):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("decision.accepted must be a boolean")
        details = _json_object(decision.details)
        if details is None:
            raise ValueError("command decision details must be a mapping")
        record: dict[str, object] = {
            "version": SITE_CONTROL_VERSION,
            "role": validated_role,
            "request_id": command.request_id,
            "command": command.command,
            "accepted": decision.accepted,
            "reason": decision.reason,
            "details": details,
            "completed_at_monotonic": time.monotonic(),
            "pid": os.getpid(),
        }
        _write_json_atomic(self.role_dir(validated_role) / COMMAND_RESULT_FILE, record)
        return record

    def read_command_result(
        self,
        role: str,
        *,
        request_id: str | None = None,
    ) -> dict[str, object] | None:
        """Read one command result, optionally requiring a matching request ID."""
        validated_role = require_role_name(role)
        exists, payload = _read_json_object(self.role_dir(validated_role) / COMMAND_RESULT_FILE)
        if not exists or payload is None or payload.get("version") != SITE_CONTROL_VERSION:
            return None
        if payload.get("role") != validated_role or not isinstance(payload.get("accepted"), bool):
            return None
        if payload.get("command") not in {"stop_accepting", "close"}:
            return None
        if request_id is not None and payload.get("request_id") != request_id:
            return None
        return payload


def _parse_command(payload: Mapping[str, object]) -> LocalCommand | None:
    if payload.get("version") != SITE_CONTROL_VERSION:
        return None
    request_id = payload.get("request_id")
    command = payload.get("command")
    requested_at = payload.get("requested_at_monotonic")
    if not isinstance(request_id, str) or not request_id.strip():
        return None
    if command not in {"stop_accepting", "close"}:
        return None
    if isinstance(requested_at, bool) or not isinstance(requested_at, (int, float)):
        return None
    monotonic = float(requested_at)
    if not math.isfinite(monotonic):
        return None
    return LocalCommand(
        request_id=request_id,
        command=cast(str, command),
        requested_at_monotonic=monotonic,
    )


type StatusFactory = Callable[[], Mapping[str, object]]
type CommandHandler = Callable[[LocalCommand], Awaitable[ControlDecision]]
type SnapshotCallback = Callable[[SiteAdmissionSnapshot], None]


class SiteControlWatcher:
    """Observe local markers, publish status, and execute one service-owned command loop."""

    def __init__(
        self,
        store: SiteControlStore,
        role: str,
        *,
        gate: SiteAdmissionGate | None = None,
        status_factory: StatusFactory | None = None,
        command_handler: CommandHandler | None = None,
        on_snapshot: SnapshotCallback | None = None,
        expected_site_id: str | None = None,
        expected_router_endpoint: str | None = None,
        poll_interval_s: float = _DEFAULT_POLL_INTERVAL_S,
    ) -> None:
        self._store = store
        self._role = require_role_name(role)
        self._gate = gate
        self._status_factory = status_factory
        self._command_handler = command_handler
        self._on_snapshot = on_snapshot
        self._expected_site_id = expected_site_id
        self._expected_router_endpoint = expected_router_endpoint
        self._poll_interval_s = _require_positive_finite(
            poll_interval_s,
            label="poll_interval_s",
        )

    async def run(self) -> LocalCommand | None:
        """Run until an accepted close command or task cancellation."""
        handled_request_id: str | None = None
        while True:
            snapshot = await asyncio.to_thread(
                self._store.snapshot,
                expected_site_id=self._expected_site_id,
                expected_router_endpoint=self._expected_router_endpoint,
            )
            if self._gate is not None:
                self._gate.apply(snapshot)
            if self._on_snapshot is not None:
                try:
                    self._on_snapshot(snapshot)
                except Exception as exc:
                    _LOGGER.warning(
                        "site snapshot callback failed",
                        extra={
                            "event": "site_snapshot_callback_failed",
                            "reason": type(exc).__name__,
                        },
                    )

            if self._status_factory is not None:
                try:
                    await asyncio.to_thread(
                        self._store.write_status,
                        self._role,
                        self._status_factory(),
                    )
                except Exception as exc:
                    _LOGGER.warning(
                        "local status write failed",
                        extra={
                            "event": "local_status_write_failed",
                            "reason": type(exc).__name__,
                        },
                    )

            try:
                command = await asyncio.to_thread(self._store.read_command, self._role)
            except Exception as exc:
                _LOGGER.warning(
                    "local command read failed",
                    extra={
                        "event": "local_command_read_failed",
                        "reason": type(exc).__name__,
                    },
                )
                command = None

            if command is not None and command.request_id != handled_request_id:
                existing = await asyncio.to_thread(
                    self._store.read_command_result,
                    self._role,
                    request_id=command.request_id,
                )
                decision: ControlDecision
                if existing is not None:
                    decision = ControlDecision(
                        accepted=bool(existing["accepted"]),
                        reason=str(existing.get("reason", "")),
                    )
                elif self._command_handler is None:
                    decision = ControlDecision(False, "UNSUPPORTED_COMMAND")
                else:
                    try:
                        decision = await self._command_handler(command)
                    except Exception as exc:
                        decision = ControlDecision(False, type(exc).__name__)
                handled_request_id = command.request_id
                if existing is None:
                    try:
                        await asyncio.to_thread(
                            self._store.write_command_result,
                            self._role,
                            command=command,
                            decision=decision,
                        )
                    except Exception as exc:
                        _LOGGER.warning(
                            "local command result write failed",
                            extra={
                                "event": "local_command_result_write_failed",
                                "operation": command.command,
                                "reason": type(exc).__name__,
                            },
                        )
                        decision = ControlDecision(False, "RESULT_WRITE_FAILED")
                _LOGGER.info(
                    "local command handled",
                    extra={
                        "event": "local_command_handled",
                        "operation": command.command,
                        "outcome": "accepted" if decision.accepted else "refused",
                        "reason": decision.reason,
                    },
                )
                if decision.accepted and command.command == "close":
                    return command

            await asyncio.sleep(self._poll_interval_s)


__all__ = [
    "ADMISSION_FILE",
    "COMMAND_FILE",
    "COMMAND_RESULT_FILE",
    "DRAINING_FILE",
    "FAULT_FILE",
    "READY_FILE",
    "SITE_CONTROL_VERSION",
    "STATUS_FILE",
    "CommandHandler",
    "ControlDecision",
    "LocalCommand",
    "SiteAdmissionGate",
    "SiteAdmissionSnapshot",
    "SiteControlError",
    "SiteControlStore",
    "SiteControlWatcher",
    "SiteDrainingError",
    "SiteState",
    "SnapshotCallback",
    "StatusFactory",
    "require_role_name",
]
