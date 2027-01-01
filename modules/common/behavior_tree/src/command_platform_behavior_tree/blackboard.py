"""Thread-safe per-Goal Blackboard storage with isolated mutable values."""

from __future__ import annotations

# Blackboard and activation generation checks intentionally coordinate on one Goal lock.
# pyright: reportPrivateUsage=false
import copy
import inspect
from collections.abc import Callable
from threading import RLock
from typing import cast

from google.protobuf.message import Message

from command_platform_behavior_tree.lifecycle import Activation, Scope

_MISSING = object()


class BlackboardError(RuntimeError):
    """Base error for invalid Blackboard use."""


class BlackboardScopeError(BlackboardError):
    """Raised when an activation and Blackboard do not share a Goal lock."""


def _require_key(key: object) -> str:
    if not isinstance(key, str):
        raise TypeError("blackboard key must be a string")
    if not key:
        raise ValueError("blackboard key must not be empty")
    return key


def _clone_message(value: Message) -> Message:
    clone: Message = type(value)()
    clone.CopyFrom(value)
    return clone


def _clone[ValueT](value: ValueT) -> ValueT:
    if isinstance(value, Message):
        return cast(ValueT, _clone_message(value))
    return cast(ValueT, copy.deepcopy(value))


class Blackboard:
    """Shared per-Goal values protected by one synchronous lock."""

    def __init__(self, *, scope: Scope | None = None) -> None:
        self._lock = RLock() if scope is None else scope._lock
        self._values: dict[str, object] = {}

    def _check_write_activation_locked(self, activation: Activation | None) -> None:
        if activation is None:
            return
        if activation._lock is not self._lock:
            raise BlackboardScopeError(
                "activation and Blackboard must belong to the same Goal lock"
            )
        activation._ensure_active_locked()

    def get(self, key: str, default: object = _MISSING) -> object:
        """Return an isolated copy of a stored value or the provided default."""
        validated = _require_key(key)
        with self._lock:
            if validated not in self._values:
                if default is _MISSING:
                    raise KeyError(validated)
                return _clone(default)
            return _clone(self._values[validated])

    def set(
        self,
        key: str,
        value: object,
        *,
        activation: Activation | None = None,
    ) -> None:
        """Clone and store one value after checking activation under the same lock."""
        validated = _require_key(key)
        stored = _clone(value)
        with self._lock:
            self._check_write_activation_locked(activation)
            self._values[validated] = stored

    def set_shared(
        self,
        key: str,
        value: object,
        *,
        activation: Activation | None = None,
    ) -> None:
        """Explicit shared-area alias for Phase 1 single-area storage."""
        self.set(key, value, activation=activation)

    def delete(
        self,
        key: str,
        *,
        activation: Activation | None = None,
    ) -> None:
        """Delete one key after checking an optional activation."""
        validated = _require_key(key)
        with self._lock:
            self._check_write_activation_locked(activation)
            if validated not in self._values:
                raise KeyError(validated)
            del self._values[validated]

    def exists(self, key: str) -> bool:
        """Return whether a key currently exists."""
        validated = _require_key(key)
        with self._lock:
            return validated in self._values

    def update[ValueT](
        self,
        key: str,
        updater: Callable[[ValueT], ValueT],
        *,
        activation: Activation | None = None,
    ) -> ValueT:
        """Atomically read, synchronously transform, clone, and commit one value."""
        validated = _require_key(key)
        if not callable(updater):
            raise TypeError("blackboard updater must be callable")
        with self._lock:
            if validated not in self._values:
                raise KeyError(validated)
            self._check_write_activation_locked(activation)
            current = cast(ValueT, _clone(self._values[validated]))
            updated: object = updater(current)
            if inspect.isawaitable(updated):
                if inspect.iscoroutine(updated):
                    updated.close()
                raise TypeError("blackboard updater must be synchronous")
            self._check_write_activation_locked(activation)
            committed = cast(ValueT, _clone(updated))
            self._values[validated] = committed
            return _clone(committed)
