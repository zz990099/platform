"""UID validation and fixed Action endpoint derivation."""

from __future__ import annotations

from dataclasses import dataclass

import zenoh


class InvalidUidError(ValueError):
    """Raised when a user-provided UID cannot be used as a concrete Zenoh key."""


@dataclass(frozen=True)
class ActionEndpoints:
    """Five fixed endpoints derived from one Action base UID."""

    uid: str
    submit: str
    cancel: str
    get_result: str
    feedback: str
    status: str

    @property
    def endpoints(self) -> tuple[str, str, str, str, str]:
        """Return the five derived endpoints in protocol order."""
        return (self.submit, self.cancel, self.get_result, self.feedback, self.status)


def _validate_uid(value: object) -> str:
    """Validate a concrete UID without modifying its spelling."""
    if not isinstance(value, str):
        raise InvalidUidError("UID must be a string")
    if not value or not value.strip():
        raise InvalidUidError("UID must not be empty")
    if "*" in value:
        raise InvalidUidError("UID must not contain wildcards")
    if value.endswith("/"):
        raise InvalidUidError("UID must not end with '/'")
    try:
        zenoh.KeyExpr(value)
    except zenoh.ZError as exc:
        raise InvalidUidError(f"UID is not a valid Zenoh key expression: {value!r}") from exc
    return value


def validate_uid(uid: str) -> str:
    """Validate and return a concrete Zenoh UID unchanged."""
    return _validate_uid(uid)


def action_endpoints(uid: str) -> ActionEndpoints:
    """Derive the five fixed Action endpoints from a validated base UID."""
    base = validate_uid(uid)
    return ActionEndpoints(
        uid=base,
        submit=f"{base}/submit",
        cancel=f"{base}/cancel",
        get_result=f"{base}/get_result",
        feedback=f"{base}/feedback",
        status=f"{base}/status",
    )
