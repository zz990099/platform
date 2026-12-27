"""Sanitized structured run records for PR10 observability checks."""

from __future__ import annotations

import json
from dataclasses import dataclass

_FORBIDDEN_MARKERS = (
    "BEGIN PRIVATE KEY",
    "BEGIN RSA PRIVATE KEY",
    "BEGIN EC PRIVATE KEY",
    "connect_private_key",
    "listen_private_key",
)


@dataclass(frozen=True, slots=True)
class RunRecord:
    """One sanitized operation record correlated by UID and call identifier."""

    uid: str
    call_id: str
    operation: str
    elapsed_ms: float
    peak: int
    error: str | None = None

    def as_dict(self) -> dict[str, object]:
        """Return a JSON-serializable record with stable field names."""
        return {
            "uid": self.uid,
            "call_id": self.call_id,
            "operation": self.operation,
            "elapsed_ms": round(self.elapsed_ms, 3),
            "peak": self.peak,
            "error": self.error,
        }


class RunRecorder:
    """Collect sanitized run records and reject key material before serialization."""

    def __init__(self) -> None:
        self._records: list[RunRecord] = []

    def record(
        self,
        *,
        uid: str,
        call_id: str,
        operation: str,
        elapsed_s: float,
        peak: int,
        error: str | None = None,
    ) -> None:
        """Append one operation record measured from a monotonic elapsed duration."""
        if not uid or not call_id or not operation:
            raise ValueError("run record identifiers must be non-empty")
        if elapsed_s < 0:
            raise ValueError("run record elapsed time cannot be negative")
        if peak < 1:
            raise ValueError("run record peak must be positive")
        self._records.append(
            RunRecord(
                uid=uid,
                call_id=call_id,
                operation=operation,
                elapsed_ms=elapsed_s * 1000.0,
                peak=peak,
                error=error,
            )
        )

    @property
    def records(self) -> tuple[RunRecord, ...]:
        """Return immutable view of all records collected so far."""
        return tuple(self._records)

    def to_json(self) -> str:
        """Serialize all records after rejecting private-key markers."""
        rendered = json.dumps(
            [record.as_dict() for record in self._records],
            sort_keys=True,
            separators=(",", ":"),
        )
        assert_sanitized(rendered)
        return rendered


def assert_sanitized(rendered: str) -> None:
    """Reject any record text containing PEM or private-key configuration markers."""
    for marker in _FORBIDDEN_MARKERS:
        if marker in rendered:
            raise AssertionError(f"run record contains forbidden private-key marker: {marker}")
