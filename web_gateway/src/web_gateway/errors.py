"""Structured HTTP errors shared by Web Gateway routes and aggregators."""

from __future__ import annotations

from web_gateway.models import ErrorResponse


def stable_error_code(candidate: object, fallback: str) -> str:
    """Keep a non-empty trimmed error code, otherwise use the fixed fallback."""
    if isinstance(candidate, str) and candidate and candidate == candidate.strip():
        return candidate
    return fallback


class GatewayHttpError(Exception):
    """One error mapped to a stable HTTP status, code, and message."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        field: str | None = None,
    ) -> None:
        normalized_code = stable_error_code(code, "GATEWAY_ERROR")
        normalized_message = message.strip()
        if not normalized_message:
            normalized_message = normalized_code
        super().__init__(normalized_message)
        self.status_code = status_code
        self.code = normalized_code
        self.message = normalized_message
        self.field = field

    def as_response(self) -> ErrorResponse:
        """Return the validated browser error body."""
        return ErrorResponse(
            code=self.code,
            message=self.message,
            field=self.field,
        )


__all__ = ["GatewayHttpError", "stable_error_code"]
