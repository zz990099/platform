"""Structured JSON logging and correlation-field tests."""

from __future__ import annotations

import io
import json
import logging
import sys

import pytest

from command_platform_runtime import (
    JsonLogFormatter,
    configure_structured_logging,
    correlation_fields,
)

pytestmark = pytest.mark.unit


def _record(**extra: object) -> logging.LogRecord:
    record = logging.LogRecord(
        name="task_control.manager",
        level=logging.INFO,
        pathname=__file__,
        lineno=10,
        msg="task registered",
        args=(),
        exc_info=None,
    )
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_json_formatter_keeps_allowlisted_fields_and_drops_sensitive_extras() -> None:
    formatter = JsonLogFormatter("task-control")
    record = _record(
        event="task_registered",
        request_id="req-1",
        task_id="task-1",
        goal_id="goal-1",
        claim_id="claim-1",
        device_id="UAV-001",
        outcome="registered",
        secret_token="must-not-appear",
        authorization="Bearer must-not-appear",
        reason="x" * 600,
        bad_number=float("nan"),
    )
    payload = json.loads(formatter.format(record))
    assert payload["service"] == "task-control"
    assert payload["event"] == "task_registered"
    assert payload["request_id"] == "req-1"
    assert payload["task_id"] == "task-1"
    assert payload["goal_id"] == "goal-1"
    assert payload["claim_id"] == "claim-1"
    assert payload["device_id"] == "UAV-001"
    assert len(payload["reason"]) == 512
    assert "secret_token" not in payload
    assert "authorization" not in payload
    assert "bad_number" not in payload
    assert "must-not-appear" not in formatter.format(record)


def test_json_formatter_includes_exception_and_validates_service() -> None:
    formatter = JsonLogFormatter("web-gateway")
    try:
        raise RuntimeError("code only")
    except RuntimeError:
        record = logging.LogRecord(
            name="web_gateway.app",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="unexpected failure",
            args=(),
            exc_info=__import__("sys").exc_info(),
        )
    payload = json.loads(formatter.format(record))
    assert payload["level"] == "ERROR"
    assert "RuntimeError: code only" in payload["exception"]
    with pytest.raises(ValueError, match="service"):
        JsonLogFormatter(" ")


def test_configure_structured_logging_is_idempotent_and_uses_stream() -> None:
    output = io.StringIO()
    logger = configure_structured_logging("resource-manager", stream=output)
    handler_count = len(logger.handlers)
    logger = configure_structured_logging("resource-manager", stream=output)
    assert len(logger.handlers) == handler_count
    marked = [
        handler
        for handler in logger.handlers
        if getattr(handler, "_command_platform_structured", False)
    ]
    assert len(marked) == 1
    logging.getLogger("resource_manager.test").info(
        "resource acquired",
        extra=correlation_fields(
            event="resource_acquired",
            device_id="ROBOT-001",
            claim_id="claim-1",
            dropped="ignored",
        ),
    )
    lines = [line for line in output.getvalue().splitlines() if line]
    payload = json.loads(lines[-1])
    assert payload["event"] == "resource_acquired"
    assert payload["device_id"] == "ROBOT-001"
    assert payload["claim_id"] == "claim-1"
    assert "dropped" not in payload
    with pytest.raises(TypeError, match="logging level"):
        configure_structured_logging("x", level=True)  # type: ignore[arg-type]


def test_default_handler_uses_current_stderr_without_retaining_closed_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default handler survives test capture replacement between log emissions."""
    first = io.StringIO()
    second = io.StringIO()
    monkeypatch.setattr(sys, "stderr", first)
    root = configure_structured_logging("task-control")
    try:
        monkeypatch.setattr(sys, "stderr", second)
        logging.getLogger("task_control.dynamic").info(
            "dynamic stream",
            extra={"event": "dynamic_stream"},
        )
        assert first.getvalue() == ""
        payload = json.loads(second.getvalue().strip())
        assert payload["event"] == "dynamic_stream"
        assert payload["service"] == "task-control"
    finally:
        for handler in tuple(root.handlers):
            if getattr(handler, "_command_platform_structured", False):
                root.removeHandler(handler)
