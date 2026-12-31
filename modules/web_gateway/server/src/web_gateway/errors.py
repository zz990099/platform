"""Structured HTTP errors shared by Web Gateway routes and aggregators."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import cast

from command_platform_sdk import ServiceCallError, ServiceTimeoutError, ServiceUnavailableError
from command_platform_sdk.platform.contract.v1 import error_pb2
from web_gateway.models import ErrorResponse
from web_gateway.values import validate_identifier

UNAVAILABLE_ERROR_CODES = frozenset(
    {
        error_pb2.ERROR_CODE_UNAVAILABLE,
        error_pb2.ERROR_CODE_BUSY,
        error_pb2.ERROR_CODE_SERVER_CLOSING,
    }
)
_VALIDATION_PREFIXES = frozenset({"body", "query", "path", "header", "cookie"})

type ServiceReasonMap = Mapping[str, tuple[int, str | None]]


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


def service_http_error(
    exc: ServiceCallError,
    *,
    not_found_reason: str | None,
    timeout_code: str,
    unavailable_code: str,
    failed_code: str,
    reason_map: ServiceReasonMap | None = None,
) -> GatewayHttpError:
    """Map one SDK service failure to the stable HTTP error contract."""
    message = str(exc).strip() or failed_code
    if not_found_reason is not None and exc.reason == not_found_reason:
        return GatewayHttpError(404, not_found_reason, message)
    if isinstance(exc, ServiceTimeoutError) or exc.code == error_pb2.ERROR_CODE_TIMEOUT:
        return GatewayHttpError(504, timeout_code, message)
    if isinstance(exc, ServiceUnavailableError) or exc.code in UNAVAILABLE_ERROR_CODES:
        return GatewayHttpError(
            503,
            stable_error_code(exc.reason, unavailable_code),
            message,
        )
    if reason_map is not None and exc.reason in reason_map:
        status_code, candidate_code = reason_map[exc.reason]
        return GatewayHttpError(
            status_code,
            stable_error_code(candidate_code or exc.reason, failed_code),
            message,
        )
    return GatewayHttpError(
        502,
        stable_error_code(exc.reason, failed_code),
        message,
    )


def proto_error_http(
    error: error_pb2.Error,
    *,
    not_found_reason: str | None,
    timeout_code: str,
    unavailable_code: str,
    failed_code: str,
) -> GatewayHttpError:
    """Map one structured response Error without changing Device Manager semantics."""
    message = error.message.strip() or error.reason.strip() or failed_code
    if not_found_reason is not None and error.reason == not_found_reason:
        return GatewayHttpError(404, not_found_reason, message)
    if error.code == error_pb2.ERROR_CODE_TIMEOUT:
        return GatewayHttpError(504, timeout_code, message)
    if error.code in UNAVAILABLE_ERROR_CODES:
        return GatewayHttpError(
            503,
            stable_error_code(error.reason, unavailable_code),
            message,
        )
    return GatewayHttpError(
        502,
        stable_error_code(error.reason, failed_code),
        message,
    )


def _validation_field(location: object) -> str | None:
    if not isinstance(location, (list, tuple)):
        return None
    parts: list[str] = []
    for index, raw_part in enumerate(cast(Sequence[object], location)):
        if index == 0 and isinstance(raw_part, str) and raw_part in _VALIDATION_PREFIXES:
            continue
        if isinstance(raw_part, (str, int)):
            parts.append(str(raw_part))
    if not parts:
        return None
    try:
        return validate_identifier(".".join(parts))
    except ValueError:
        return None


def validation_http_error(
    errors: Sequence[Mapping[str, object]],
    *,
    status_code: int = 422,
    code: str = "INVALID_REQUEST",
) -> GatewayHttpError:
    """Convert Pydantic or FastAPI validation errors into one browser error."""
    if not errors:
        return GatewayHttpError(status_code, code, "request validation failed")
    first = errors[0]
    raw_message = first.get("msg")
    message = (
        raw_message.strip()
        if isinstance(raw_message, str) and raw_message.strip()
        else "request validation failed"
    )
    return GatewayHttpError(
        status_code,
        code,
        message,
        field=_validation_field(first.get("loc")),
    )


__all__ = [
    "UNAVAILABLE_ERROR_CODES",
    "GatewayHttpError",
    "ServiceReasonMap",
    "proto_error_http",
    "service_http_error",
    "stable_error_code",
    "validation_http_error",
]
