"""Secret-safe JSON standard-output logging with fixed correlation fields."""

from __future__ import annotations

import json
import logging
import math
import sys
from datetime import UTC, datetime
from typing import Any, TextIO

CORRELATION_FIELDS = (
    "event",
    "request_id",
    "task_id",
    "goal_id",
    "claim_id",
    "device_id",
    "operation",
    "outcome",
    "status",
    "reason",
    "role",
    "site_id",
    "method",
    "path",
    "status_code",
)
_MAX_FIELD_LENGTH = 512


def _safe_value(value: object) -> str | int | float | bool | None:
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    text = str(value)
    if len(text) > _MAX_FIELD_LENGTH:
        return text[:_MAX_FIELD_LENGTH]
    return text


class JsonLogFormatter(logging.Formatter):
    """Render only fixed metadata and correlation fields as one JSON object."""

    def __init__(self, service: str) -> None:
        if not service.strip():
            raise ValueError("service must be a non-empty string")
        super().__init__()
        self._service = service.strip()

    def format(self, record: logging.LogRecord) -> str:
        """Return one single-line JSON record without dumping arbitrary extras."""
        payload: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC)
            .isoformat()
            .replace("+00:00", "Z"),
            "level": record.levelname,
            "service": self._service,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for field_name in CORRELATION_FIELDS:
            value = getattr(record, field_name, None)
            if value is not None:
                payload[field_name] = _safe_value(value)
        if record.exc_info is not None:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(
            payload,
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )


def configure_structured_logging(
    service: str,
    *,
    stream: TextIO | None = None,
    level: int = logging.INFO,
) -> logging.Logger:
    """Install one idempotent JSON handler on the root logger for a process."""
    if not isinstance(level, int) or isinstance(level, bool):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise TypeError("level must be an integer logging level")
    output = sys.stderr if stream is None else stream
    root = logging.getLogger()
    root.setLevel(level)
    for existing in tuple(root.handlers):
        if bool(getattr(existing, "_command_platform_structured", False)):
            root.removeHandler(existing)
    handler: logging.Handler = (
        _StructuredStreamHandler(output) if stream is not None else _DynamicStderrHandler()
    )
    handler.setFormatter(JsonLogFormatter(service))
    root.addHandler(handler)
    return root


class _StructuredStreamHandler(logging.StreamHandler):  # pyright: ignore[reportMissingTypeArgument]
    """Stream handler marked so repeated process setup is idempotent."""

    _command_platform_structured = True


class _DynamicStderrHandler(logging.Handler):
    """Resolve current ``sys.stderr`` on each emit to avoid retaining closed test streams."""

    _command_platform_structured = True

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.format(record)
            sys.stderr.write(f"{message}\n")
            sys.stderr.flush()
        except Exception:
            self.handleError(record)


def correlation_fields(**values: Any) -> dict[str, object]:
    """Build a logging ``extra`` mapping while dropping non-whitelisted fields."""
    return {
        field_name: value
        for field_name, value in values.items()
        if field_name in CORRELATION_FIELDS and value is not None
    }


__all__ = [
    "CORRELATION_FIELDS",
    "JsonLogFormatter",
    "configure_structured_logging",
    "correlation_fields",
]
