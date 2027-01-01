"""Thread-safe per-Goal Blackboard storage with scoped aliases and isolation."""

from __future__ import annotations

# Blackboard and activation generation checks intentionally coordinate on one Goal lock.
# pyright: reportPrivateUsage=false
import copy
import inspect
import re
from collections.abc import Callable
from dataclasses import dataclass
from threading import RLock
from typing import cast

from google.protobuf.message import Message

from command_platform_behavior_tree.field_path import (
    PROTOBUF_PATH_ABSENT,
    FieldPathError,
    read_protobuf_field_path,
)
from command_platform_behavior_tree.lifecycle import Activation, Scope

_MISSING = object()
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class BlackboardError(RuntimeError):
    """Base error for invalid Blackboard use."""


class BlackboardScopeError(BlackboardError):
    """Raised when a Blackboard view and scope do not share one Goal."""


class BlackboardAliasError(BlackboardError):
    """Raised for duplicate aliases or an alias cycle."""


class BlackboardReadOnlyError(BlackboardError):
    """Raised when a write targets a read-only mapping."""


class BlackboardPathError(BlackboardError):
    """Raised when a referenced Protobuf field path is invalid or unavailable."""


def _require_key(key: object) -> str:
    if not isinstance(key, str):
        raise TypeError("blackboard key must be a string")
    if not key:
        raise ValueError("blackboard key must not be empty")
    return key


def _require_bool(value: object, *, label: str) -> bool:
    if not isinstance(value, bool):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise TypeError(f"{label} must be a bool")
    return value


def _clone_message(value: Message) -> Message:
    clone: Message = type(value)()
    clone.CopyFrom(value)
    return clone


def _clone[ValueT](value: ValueT) -> ValueT:
    if isinstance(value, Message):
        return cast(ValueT, _clone_message(value))
    return cast(ValueT, copy.deepcopy(value))


@dataclass(slots=True)
class _ResolvedTarget:
    scope: Scope | None
    key: str
    shared: bool
    read_only: bool
    path: tuple[str, ...] = ()
    constant: object = _MISSING


class BlackboardReference:
    """Immutable location created by one Goal Blackboard view."""

    __slots__ = ("_board", "_constant", "_key", "_path", "_read_only", "_shared")

    def __init__(
        self,
        *,
        board: Blackboard,
        key: str,
        shared: bool,
        read_only: bool,
        path: tuple[str, ...] = (),
        constant: object = _MISSING,
    ) -> None:
        if not isinstance(board, Blackboard):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("board must be a Blackboard")
        self._board = board
        self._key = _require_key(key)
        self._shared = _require_bool(shared, label="shared")
        self._read_only = _require_bool(read_only, label="read_only")
        if not isinstance(path, tuple):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("path must be a tuple")
        for segment in path:
            if not isinstance(segment, str) or _IDENTIFIER.fullmatch(segment) is None:  # pyright: ignore[reportUnnecessaryIsInstance]
                raise ValueError("field path segments must be identifiers")
        self._path = path
        self._constant = constant

    @property
    def key(self) -> str:
        """Return the referenced key name."""
        return self._key

    @property
    def shared(self) -> bool:
        """Return whether the reference addresses the Goal shared area."""
        return self._shared

    @property
    def read_only(self) -> bool:
        """Return whether writes through this reference must be rejected."""
        return self._read_only

    @property
    def scope(self) -> Scope | None:
        """Return the scope whose local area this reference addresses."""
        return None if self._shared else self._board._scope

    @property
    def path(self) -> tuple[str, ...]:
        """Return the read-only Protobuf field path applied after final key lookup."""
        return self._path

    def with_read_only(self, read_only: bool = True) -> BlackboardReference:
        """Return another reference with an explicit read-only policy."""
        if not isinstance(read_only, bool):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("read_only must be a bool")
        if not read_only and (self._path or self._constant is not _MISSING):
            raise ValueError("field-path and constant references are always read-only")
        return BlackboardReference(
            board=self._board,
            key=self._key,
            shared=self._shared,
            read_only=read_only,
            path=self._path,
            constant=self._constant,
        )


class Blackboard:
    """One Goal's shared store and scope-local views protected by one lock."""

    def __init__(self, *, scope: Scope | None = None) -> None:
        if scope is not None and not isinstance(scope, Scope):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("scope must be a behavior-tree Scope")
        self._lock = RLock() if scope is None else scope._lock
        self._scope = scope
        self._root_scope = scope
        self._store_token = object()
        self._shared_values: dict[str, object] = {}
        self._local_values: dict[Scope | None, dict[str, object]] = {scope: {}}
        self._aliases: dict[Scope | None, dict[str, BlackboardReference]] = {scope: {}}

    def _new_view_locked(self, scope: Scope) -> Blackboard:
        view = Blackboard.__new__(Blackboard)
        view._lock = self._lock
        view._scope = scope
        view._root_scope = self._root_scope
        view._store_token = self._store_token
        view._shared_values = self._shared_values
        view._local_values = self._local_values
        view._aliases = self._aliases
        self._local_values.setdefault(scope, {})
        self._aliases.setdefault(scope, {})
        return view

    def for_scope(self, scope: Scope) -> Blackboard:
        """Return a local view backed by the same per-Goal store and lock."""
        if not isinstance(scope, Scope):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("scope must be a behavior-tree Scope")
        with self._lock:
            if self._root_scope is None:
                raise BlackboardScopeError(
                    "a standalone Blackboard cannot create scope-local views"
                )
            current: Scope | None = scope
            while current is not None and current is not self._root_scope:
                current = current._parent
            if current is not self._root_scope or scope._lock is not self._lock:
                raise BlackboardScopeError("scope-local views must belong to the Blackboard's Goal")
            return self._new_view_locked(scope)

    def belongs_to(self, scope: Scope) -> bool:
        """Return whether this view belongs to one scope in the same Goal tree."""
        if not isinstance(scope, Scope):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("scope must be a behavior-tree Scope")
        if self._root_scope is None:
            return False
        current: Scope | None = scope
        while current is not None:
            if current is self._root_scope:
                return True
            current = current.parent
        return False

    def reference(
        self,
        key: str,
        *,
        shared: bool = False,
        read_only: bool = False,
        path: tuple[str, ...] = (),
    ) -> BlackboardReference:
        """Create one durable location that follows current alias bindings at access."""
        validated = _require_key(key)
        shared_value = _require_bool(shared, label="shared")
        read_only_value = _require_bool(read_only, label="read_only")
        if not isinstance(path, tuple):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("path must be a tuple")
        if path:
            read_only_value = True
        return BlackboardReference(
            board=self,
            key=validated,
            shared=shared_value,
            read_only=read_only_value,
            path=path,
        )

    def constant_reference(self, value: object) -> BlackboardReference:
        """Create one read-only alias value cloned on every read."""
        return BlackboardReference(
            board=self,
            key="constant",
            shared=False,
            read_only=True,
            constant=_clone(value),
        )

    def bind_alias(self, alias: str, reference: BlackboardReference) -> None:
        """Bind one local alias to a live parent/shared location."""
        validated = _require_key(alias)
        if not isinstance(reference, BlackboardReference):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("reference must be a BlackboardReference")
        with self._lock:
            if reference._board._store_token is not self._store_token:
                raise BlackboardScopeError(
                    "alias references must belong to the same Goal Blackboard"
                )
            aliases = self._aliases.setdefault(self._scope, {})
            if validated in aliases:
                raise BlackboardAliasError(f"blackboard alias {validated!r} is already bound")
            aliases[validated] = reference
            try:
                self._resolve_target_locked(validated, shared=False)
            except BlackboardAliasError:
                del aliases[validated]
                raise

    def _resolve_target_locked(
        self,
        key: str,
        *,
        shared: bool,
    ) -> _ResolvedTarget:
        if shared:
            return _ResolvedTarget(scope=None, key=key, shared=True, read_only=False)

        current_scope = self._scope
        current_key = key
        read_only = False
        collected_paths: list[tuple[str, ...]] = []
        visited: set[tuple[Scope | None, str]] = set()
        while True:
            marker = (current_scope, current_key)
            if marker in visited:
                raise BlackboardAliasError(f"blackboard alias cycle detected at {current_key!r}")
            visited.add(marker)
            reference = self._aliases.get(current_scope, {}).get(current_key)
            if reference is None:
                return _ResolvedTarget(
                    scope=current_scope,
                    key=current_key,
                    shared=False,
                    read_only=read_only,
                    path=tuple(
                        segment
                        for current_path in reversed(collected_paths)
                        for segment in current_path
                    ),
                )
            read_only = read_only or reference._read_only
            collected_paths.append(reference._path)
            if reference._constant is not _MISSING:
                return _ResolvedTarget(
                    scope=None,
                    key="",
                    shared=False,
                    read_only=True,
                    path=tuple(
                        segment
                        for current_path in reversed(collected_paths)
                        for segment in current_path
                    ),
                    constant=reference._constant,
                )
            if reference._shared:
                return _ResolvedTarget(
                    scope=None,
                    key=reference._key,
                    shared=True,
                    read_only=read_only,
                    path=tuple(
                        segment
                        for current_path in reversed(collected_paths)
                        for segment in current_path
                    ),
                )
            current_scope = reference._board._scope
            current_key = reference._key

    def _target_values_locked(
        self,
        target: _ResolvedTarget,
    ) -> dict[str, object]:
        if target.shared:
            return self._shared_values
        return self._local_values[target.scope]

    def _check_write_activation_locked(self, activation: Activation | None) -> None:
        if activation is None:
            return
        if activation._lock is not self._lock:
            raise BlackboardScopeError(
                "activation and Blackboard must belong to the same Goal lock"
            )
        activation._ensure_active_locked()

    def _check_writable_locked(
        self,
        target: _ResolvedTarget,
        activation: Activation | None,
    ) -> None:
        self._check_write_activation_locked(activation)
        if target.read_only or target.path or target.constant is not _MISSING:
            raise BlackboardReadOnlyError(f"blackboard mapping to {target.key!r} is read-only")

    def get(self, key: str, default: object = _MISSING) -> object:
        """Return an isolated copy from the current scope or an alias target."""
        return self._get(key, default, shared=False)

    def get_shared(self, key: str, default: object = _MISSING) -> object:
        """Return an isolated copy from the Goal-wide shared area."""
        return self._get(key, default, shared=True)

    def _get(self, key: str, default: object, *, shared: bool) -> object:
        validated = _require_key(key)
        with self._lock:
            target = self._resolve_target_locked(validated, shared=shared)
            raw: object
            if target.constant is not _MISSING:
                raw = target.constant
            else:
                values = self._target_values_locked(target)
                if target.key not in values:
                    if default is _MISSING:
                        raise KeyError(validated)
                    return _clone(default)
                raw = values[target.key]
            value = _clone(raw)
            if target.path:
                try:
                    value = read_protobuf_field_path(value, target.path)
                except FieldPathError as exc:
                    raise BlackboardPathError(str(exc)) from exc
                if value is PROTOBUF_PATH_ABSENT:
                    if default is _MISSING:
                        raise KeyError(validated)
                    return _clone(default)
            return _clone(value)

    def set(
        self,
        key: str,
        value: object,
        *,
        activation: Activation | None = None,
    ) -> None:
        """Clone and write one local key or explicit alias target atomically."""
        validated = _require_key(key)
        stored = _clone(value)
        with self._lock:
            target = self._resolve_target_locked(validated, shared=False)
            self._check_writable_locked(target, activation)
            self._target_values_locked(target)[target.key] = stored

    def set_shared(
        self,
        key: str,
        value: object,
        *,
        activation: Activation | None = None,
    ) -> None:
        """Clone and write one Goal-wide shared key."""
        validated = _require_key(key)
        stored = _clone(value)
        with self._lock:
            target = self._resolve_target_locked(validated, shared=True)
            self._check_writable_locked(target, activation)
            self._target_values_locked(target)[target.key] = stored

    def delete(
        self,
        key: str,
        *,
        activation: Activation | None = None,
    ) -> None:
        """Delete one local key or explicit alias target."""
        self._delete(key, shared=False, activation=activation)

    def delete_shared(
        self,
        key: str,
        *,
        activation: Activation | None = None,
    ) -> None:
        """Delete one Goal-wide shared key."""
        self._delete(key, shared=True, activation=activation)

    def _delete(
        self,
        key: str,
        *,
        shared: bool,
        activation: Activation | None,
    ) -> None:
        validated = _require_key(key)
        with self._lock:
            target = self._resolve_target_locked(validated, shared=shared)
            self._check_writable_locked(target, activation)
            values = self._target_values_locked(target)
            if target.key not in values:
                raise KeyError(validated)
            del values[target.key]

    def exists(self, key: str) -> bool:
        """Return whether a local key or explicit alias target currently exists."""
        return self._exists(key, shared=False)

    def exists_shared(self, key: str) -> bool:
        """Return whether a Goal-wide shared key currently exists."""
        return self._exists(key, shared=True)

    def clear_local(self) -> None:
        """Remove current-scope local values while preserving aliases and shared data."""
        with self._lock:
            self._local_values[self._scope].clear()

    def _exists(self, key: str, *, shared: bool) -> bool:
        validated = _require_key(key)
        with self._lock:
            target = self._resolve_target_locked(validated, shared=shared)
            if target.constant is not _MISSING:
                raw = target.constant
            else:
                values = self._target_values_locked(target)
                if target.key not in values:
                    return False
                raw = values[target.key]
            if not target.path:
                return True
            try:
                read = read_protobuf_field_path(_clone(raw), target.path)
            except FieldPathError:
                return False
            return read is not PROTOBUF_PATH_ABSENT

    def update[ValueT](
        self,
        key: str,
        updater: Callable[[ValueT], ValueT],
        *,
        activation: Activation | None = None,
    ) -> ValueT:
        """Atomically resolve, check, transform, and commit one local/alias value."""
        return self._update(key, updater, shared=False, activation=activation)

    def update_shared[ValueT](
        self,
        key: str,
        updater: Callable[[ValueT], ValueT],
        *,
        activation: Activation | None = None,
    ) -> ValueT:
        """Atomically transform and commit one Goal-wide shared value."""
        return self._update(key, updater, shared=True, activation=activation)

    def _update[ValueT](
        self,
        key: str,
        updater: Callable[[ValueT], ValueT],
        *,
        shared: bool,
        activation: Activation | None,
    ) -> ValueT:
        validated = _require_key(key)
        if not callable(updater):
            raise TypeError("blackboard updater must be callable")
        with self._lock:
            target = self._resolve_target_locked(validated, shared=shared)
            self._check_writable_locked(target, activation)
            values = self._target_values_locked(target)
            if target.key not in values:
                raise KeyError(validated)
            current = cast(ValueT, _clone(values[target.key]))
            updated: object = updater(current)
            if inspect.isawaitable(updated):
                if inspect.iscoroutine(updated):
                    updated.close()
                raise TypeError("blackboard updater must be synchronous")
            self._check_writable_locked(target, activation)
            committed = cast(ValueT, _clone(updated))
            values[target.key] = committed
            return _clone(committed)
