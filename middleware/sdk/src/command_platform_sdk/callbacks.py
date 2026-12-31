"""Shared callback signature validation helpers."""

from __future__ import annotations

import inspect


def _is_async_callable(callback: object) -> bool:
    """Return whether a callable is an async function or async callable object."""
    if not callable(callback):
        return False
    if inspect.iscoroutinefunction(callback):
        return True
    return inspect.iscoroutinefunction(type(callback).__call__)


def require_sync_callback(callback: object, *, label: str) -> None:
    """Require a synchronous callable for an event-loop callback entry."""
    if not callable(callback) or _is_async_callable(callback):
        raise TypeError(f"{label} must be a synchronous callable")


def require_async_callback(callback: object, *, label: str) -> None:
    """Require an async callable for an asynchronous service handler."""
    if not _is_async_callable(callback):
        raise TypeError(f"{label} must be an async callable")
