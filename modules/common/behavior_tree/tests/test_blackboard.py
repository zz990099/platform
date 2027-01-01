"""Blackboard isolation, scope mapping, aliases, concurrency, and activation tests."""

from __future__ import annotations

import asyncio
import inspect
import threading
import uuid
from collections.abc import Callable
from typing import Any, cast

import pytest
from google.protobuf import struct_pb2, wrappers_pb2

from command_platform_behavior_tree import (
    Activation,
    ActivationClosedError,
    Blackboard,
    BlackboardAliasError,
    BlackboardPathError,
    BlackboardReadOnlyError,
    BlackboardReference,
    BlackboardScopeError,
    ExecutionContext,
)

pytestmark = pytest.mark.unit


class _BlockingCopy:
    def __init__(
        self,
        started: threading.Event,
        release: threading.Event,
        value: object,
    ) -> None:
        self._started = started
        self._release = release
        self._value = value

    def __deepcopy__(self, memo: dict[int, object]) -> object:
        del memo
        self._started.set()
        if not self._release.wait(timeout=2.0):
            raise RuntimeError("copy release barrier timed out")
        return self._value


def test_blackboard_crud_defaults_and_validation() -> None:
    """Local and shared areas remain distinct and clone caller-owned values."""
    blackboard = Blackboard()
    default = [1, 2]
    returned_default = cast(list[int], blackboard.get("missing", default))
    returned_default.append(3)
    assert default == [1, 2]
    with pytest.raises(KeyError):
        blackboard.get("missing")
    with pytest.raises(KeyError):
        blackboard.get_shared("missing")

    blackboard.set("value", 3)
    blackboard.set_shared("value", 4)
    assert blackboard.exists("value")
    assert blackboard.exists_shared("value")
    assert blackboard.get("value") == 3
    assert blackboard.get_shared("value") == 4

    def add_four(current: int) -> int:
        return current + 4

    assert blackboard.update("value", add_four) == 7
    assert blackboard.update_shared("value", add_four) == 8
    assert blackboard.get("value") == 7
    assert blackboard.get_shared("value") == 8
    blackboard.delete("value")
    assert not blackboard.exists("value")
    assert blackboard.exists_shared("value")
    blackboard.delete_shared("value")
    assert not blackboard.exists_shared("value")
    with pytest.raises(KeyError):
        blackboard.delete("value")
    with pytest.raises(KeyError):
        blackboard.delete_shared("value")
    with pytest.raises(KeyError):
        blackboard.update("value", add_four)
    with pytest.raises(KeyError):
        blackboard.update_shared("value", add_four)

    with pytest.raises(TypeError):
        blackboard.set(cast(Any, 1), "value")
    with pytest.raises(ValueError):
        blackboard.set("", "value")
    with pytest.raises(TypeError):
        blackboard.update("value", cast(Any, 3))
    with pytest.raises(TypeError):
        blackboard.update_shared("value", cast(Any, 3))
    with pytest.raises(TypeError):
        blackboard.reference(cast(Any, 1))
    with pytest.raises(ValueError):
        blackboard.reference("")
    with pytest.raises(TypeError):
        blackboard.reference("value", shared=cast(Any, 1))
    with pytest.raises(TypeError):
        blackboard.reference("value", read_only=cast(Any, 1))
    with pytest.raises(TypeError):
        BlackboardReference(
            board=cast(Any, object()),
            key="value",
            shared=False,
            read_only=False,
        )


def test_blackboard_copies_lists_dicts_and_protobuf_messages() -> None:
    """Stored and returned mutable values never alias caller-visible objects."""
    blackboard = Blackboard()
    original = {"values": [1]}
    blackboard.set_shared("mapping", original)
    original["values"].append(2)
    first_read = cast(dict[str, list[int]], blackboard.get_shared("mapping"))
    first_read["values"].append(3)
    assert blackboard.get_shared("mapping") == {"values": [1]}

    message = wrappers_pb2.StringValue(value="initial")
    blackboard.set("message", message)
    message.value = "caller-mutated"
    read_message = cast(wrappers_pb2.StringValue, blackboard.get("message"))
    read_message.value = "read-mutated"
    assert cast(wrappers_pb2.StringValue, blackboard.get("message")).value == "initial"

    def append_suffix(current: wrappers_pb2.StringValue) -> wrappers_pb2.StringValue:
        return wrappers_pb2.StringValue(value=f"{current.value}-updated")

    updated = blackboard.update("message", append_suffix)
    updated.value = "returned-mutated"
    assert cast(wrappers_pb2.StringValue, blackboard.get("message")).value == "initial-updated"


def test_blackboard_update_is_atomic_under_thread_contention() -> None:
    """Concurrent read-modify-write updates do not lose committed increments."""
    blackboard = Blackboard()
    blackboard.set("counter", 0)
    barrier = threading.Barrier(9)
    errors: list[BaseException] = []

    def increment(current: int) -> int:
        return current + 1

    def worker() -> None:
        try:
            barrier.wait()
            for _ in range(1000):
                blackboard.update("counter", increment)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join()

    assert errors == []
    value = blackboard.get("counter")
    assert value == 8000
    assert isinstance(value, int)


def test_failed_or_async_update_commits_nothing() -> None:
    """Updater exceptions and accidental coroutines leave stored values intact."""
    blackboard = Blackboard()
    blackboard.set("items", [1])
    blackboard.set_shared("shared_items", [1])

    def mutate_then_fail(current: list[int]) -> list[int]:
        current.append(2)
        raise RuntimeError("no commit")

    with pytest.raises(RuntimeError, match="no commit"):
        blackboard.update("items", mutate_then_fail)
    with pytest.raises(RuntimeError, match="no commit"):
        blackboard.update_shared("shared_items", mutate_then_fail)
    assert blackboard.get("items") == [1]
    assert blackboard.get_shared("shared_items") == [1]

    created: list[Any] = []

    async def invalid_update(current: list[int]) -> list[int]:
        return current

    def return_coroutine(current: list[int]) -> list[int]:
        coroutine = invalid_update(current)
        created.append(coroutine)
        return cast(Any, coroutine)

    with pytest.raises(TypeError, match="synchronous"):
        blackboard.update("items", return_coroutine)
    assert inspect.getcoroutinestate(created[0]) == inspect.CORO_CLOSED
    assert blackboard.get("items") == [1]

    class CustomAwaitable:
        def __await__(self) -> Any:
            return iter(())

    def return_custom_awaitable(current: list[int]) -> Any:
        del current
        return CustomAwaitable()

    with pytest.raises(TypeError, match="synchronous"):
        blackboard.update("items", return_custom_awaitable)


@pytest.mark.asyncio
async def test_activation_check_and_write_are_one_protected_commit() -> None:
    """Invalid or newly stopped activations cannot commit Blackboard mutations."""
    context = ExecutionContext(
        goal_id=uuid.uuid4(),
        loop=asyncio.get_running_loop(),
    )
    token = context.scope.new_activation(label="writer")
    context.blackboard.set("items", [1], activation=token)

    def append_two(current: list[int]) -> list[int]:
        return [*current, 2]

    def append_three(current: list[int]) -> list[int]:
        return [*current, 3]

    assert context.blackboard.update(
        "items",
        append_two,
        activation=token,
    ) == [1, 2]
    token.invalidate()
    with pytest.raises(ActivationClosedError):
        context.blackboard.set("items", [9], activation=token)
    with pytest.raises(ActivationClosedError):
        context.blackboard.delete("items", activation=token)
    with pytest.raises(ActivationClosedError):
        context.blackboard.update(
            "items",
            append_three,
            activation=token,
        )
    assert context.blackboard.get("items") == [1, 2]

    stopping_token = context.scope.new_activation(label="stopping-writer")

    def stop_during_update(current: list[int]) -> list[int]:
        context.request_stop()
        current.append(99)
        return current

    with pytest.raises(ActivationClosedError):
        context.blackboard.update(
            "items",
            stop_during_update,
            activation=stopping_token,
        )
    assert context.blackboard.get("items") == [1, 2]

    standalone = Blackboard()
    other = ExecutionContext(
        goal_id=uuid.uuid4(),
        loop=asyncio.get_running_loop(),
    )
    with pytest.raises(BlackboardScopeError):
        standalone.set(
            "value",
            1,
            activation=other.scope.new_activation(),
        )


@pytest.mark.asyncio
async def test_two_goals_isolate_same_key_and_mutable_message() -> None:
    """Independent Goals with the same task ID and key never share storage."""
    loop = asyncio.get_running_loop()
    first = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
    second = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
    first_items = [1]
    second_items = [2]
    first_value = {"task_id": "same-task", "items": first_items}
    second_value = {"task_id": "same-task", "items": second_items}
    first.blackboard.set("business", first_value)
    second.blackboard.set("business", second_value)
    first_items.append(3)
    second_items.append(4)
    assert first.blackboard.get("business") == {
        "task_id": "same-task",
        "items": [1],
    }
    assert second.blackboard.get("business") == {
        "task_id": "same-task",
        "items": [2],
    }

    first_message = wrappers_pb2.StringValue(value="first")
    second_message = wrappers_pb2.StringValue(value="second")
    first.blackboard.set_shared("same", first_message)
    second.blackboard.set_shared("same", second_message)
    first_message.value = "mutated"
    second_message.value = "mutated"

    assert cast(wrappers_pb2.StringValue, first.blackboard.get_shared("same")).value == "first"
    assert cast(wrappers_pb2.StringValue, second.blackboard.get_shared("same")).value == "second"

    def replace_first(current: wrappers_pb2.StringValue) -> wrappers_pb2.StringValue:
        return wrappers_pb2.StringValue(value=f"{current.value}-updated")

    assert first.blackboard.update_shared("same", replace_first).value == "first-updated"
    assert cast(wrappers_pb2.StringValue, second.blackboard.get_shared("same")).value == "second"


@pytest.mark.asyncio
async def test_scope_views_keep_local_values_private_and_share_goal_values() -> None:
    """Local keys never traverse parents; shared keys remain Goal-wide."""
    loop = asyncio.get_running_loop()
    context = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
    root = context.blackboard
    child_scope = context.scope.create_child()
    grandchild_scope = child_scope.create_child()
    child = root.for_scope(child_scope)
    grandchild = child.for_scope(grandchild_scope)

    root.set("local", "root")
    root.set_shared("shared", {"value": "root"})
    assert root.get("local") == "root"
    assert child.get("local", None) is None
    assert grandchild.get("local", None) is None
    assert child.get_shared("shared") == {"value": "root"}
    assert grandchild.get_shared("shared") == {"value": "root"}

    child.set("local", "child")
    assert child.get("local") == "child"
    assert root.get("local") == "root"
    assert grandchild.get("local", None) is None

    grandchild.set_shared("shared", {"value": "grandchild"})
    assert root.get_shared("shared") == {"value": "grandchild"}
    assert child.get_shared("shared") == {"value": "grandchild"}

    with pytest.raises(BlackboardScopeError):
        Blackboard().for_scope(child_scope)
    with pytest.raises(TypeError):
        root.for_scope(cast(Any, object()))
    with pytest.raises(TypeError):
        Blackboard(scope=cast(Any, object()))

    other = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
    with pytest.raises(BlackboardScopeError):
        root.for_scope(other.scope)
    assert root.belongs_to(context.scope)
    assert root.belongs_to(child_scope)
    assert not root.belongs_to(other.scope)
    assert not Blackboard().belongs_to(child_scope)
    with pytest.raises(TypeError):
        root.belongs_to(cast(Any, object()))


@pytest.mark.asyncio
async def test_aliases_follow_live_storage_and_chain_without_copying() -> None:
    """Aliases resolve live final locations; read-only paths reject all mutations."""
    context = ExecutionContext(
        goal_id=uuid.uuid4(),
        loop=asyncio.get_running_loop(),
    )
    root = context.blackboard
    child_scope = context.scope.create_child()
    grandchild_scope = child_scope.create_child()
    rear_scope = grandchild_scope.create_child()
    child = root.for_scope(child_scope)
    grandchild = child.for_scope(grandchild_scope)
    rear = grandchild.for_scope(rear_scope)

    root.set("target", {"items": [1]})
    readonly_reference = root.reference("target", read_only=True)
    assert readonly_reference.key == "target"
    assert readonly_reference.shared is False
    assert readonly_reference.read_only is True
    assert readonly_reference.scope is context.scope
    child.bind_alias("readonly", readonly_reference)
    child.bind_alias("writable", root.reference("target"))
    grandchild.bind_alias("chain", child.reference("writable"))
    rear.bind_alias("end", grandchild.reference("chain"))

    read_value = cast(dict[str, list[int]], child.get("readonly"))
    read_value["items"].append(2)
    assert child.get("readonly") == {"items": [1]}
    root.set("target", {"items": [3]})
    assert child.get("readonly") == {"items": [3]}

    rear.set("end", {"items": [4]})
    assert root.get("target") == {"items": [4]}

    def append_five(current: dict[str, list[int]]) -> dict[str, list[int]]:
        return {"items": [*current["items"], 5]}

    assert rear.update("end", append_five) == {"items": [4, 5]}
    assert root.get("target") == {"items": [4, 5]}
    assert rear.exists("end")
    assert root.exists("target")

    with pytest.raises(BlackboardReadOnlyError):
        child.set("readonly", {"items": [9]})
    with pytest.raises(BlackboardReadOnlyError):
        child.delete("readonly")

    def identity(current: dict[str, list[int]]) -> dict[str, list[int]]:
        return current

    with pytest.raises(BlackboardReadOnlyError):
        child.update("readonly", identity)
    assert root.get("target") == {"items": [4, 5]}

    root.set_shared("shared", [1])
    shared_reference = root.reference("shared", shared=True)
    assert shared_reference.key == "shared"
    assert shared_reference.shared is True
    assert shared_reference.read_only is False
    assert shared_reference.scope is None
    child.bind_alias("shared_view", shared_reference)
    visible = cast(list[int], child.get("shared_view"))
    visible.append(2)
    assert root.get_shared("shared") == [1]
    child.set("shared_view", [3])
    assert root.get_shared("shared") == [3]

    def append_four(current: list[int]) -> list[int]:
        return [*current, 4]

    assert child.update("shared_view", append_four) == [3, 4]
    assert root.get_shared("shared") == [3, 4]

    def fail_alias_update(current: dict[str, list[int]]) -> dict[str, list[int]]:
        current["items"].append(99)
        raise RuntimeError("alias update failed")

    with pytest.raises(RuntimeError, match="alias update failed"):
        rear.update("end", fail_alias_update)
    assert root.get("target") == {"items": [4, 5]}

    rear.delete("end")
    assert not root.exists("target")


@pytest.mark.asyncio
async def test_field_path_and_constant_references_are_live_cloned_and_readonly() -> None:
    """Protobuf path aliases and constants stay live, isolated, and non-writable."""
    context = ExecutionContext(
        goal_id=uuid.uuid4(),
        loop=asyncio.get_running_loop(),
    )
    root = context.blackboard
    child_scope = context.scope.create_child()
    child = root.for_scope(child_scope)
    root.set_shared("message", wrappers_pb2.StringValue(value="first"))
    field_reference = root.reference(
        "message",
        shared=True,
        path=("value",),
    )
    assert field_reference.path == ("value",)
    assert field_reference.read_only is True
    with pytest.raises(ValueError, match="always read-only"):
        field_reference.with_read_only(False)
    child.bind_alias("field", field_reference)
    child.bind_alias("chained", child.reference("field"))
    assert child.get("field") == "first"
    assert child.get("chained") == "first"
    root.set_shared("message", wrappers_pb2.StringValue(value="second"))
    assert child.get("field") == "second"
    assert child.get("chained") == "second"
    assert child.exists("field")
    with pytest.raises(BlackboardReadOnlyError):
        child.set("field", "bad")
    with pytest.raises(BlackboardReadOnlyError):
        child.delete("chained")
    with pytest.raises(BlackboardReadOnlyError):
        child.update("field", lambda _value: "bad")

    constant = root.constant_reference({"items": [1]})
    with pytest.raises(ValueError, match="always read-only"):
        constant.with_read_only(False)
    child.bind_alias("constant", constant)
    first = cast(dict[str, list[int]], child.get("constant"))
    first["items"].append(2)
    assert child.get("constant") == {"items": [1]}
    assert child.exists("constant")
    with pytest.raises(BlackboardReadOnlyError):
        child.set("constant", {"items": [3]})

    root.set_shared("optional", struct_pb2.Value())
    absent_reference = root.reference(
        "optional",
        shared=True,
        path=("string_value",),
    )
    child.bind_alias("optional_value", absent_reference)
    assert not child.exists("optional_value")
    assert child.get("optional_value", "fallback") == "fallback"
    with pytest.raises(KeyError):
        child.get("optional_value")
    root.set_shared(
        "optional",
        struct_pb2.Value(string_value="present"),
    )
    assert child.exists("optional_value")
    assert child.get("optional_value") == "present"

    bad_field = root.reference(
        "message",
        shared=True,
        path=("missing",),
    )
    child.bind_alias("bad", bad_field)
    assert not child.exists("bad")
    with pytest.raises(BlackboardPathError, match="unknown field"):
        child.get("bad")
    with pytest.raises(TypeError, match="tuple"):
        root.reference("message", path=cast(Any, ["value"]))
    with pytest.raises(TypeError, match="tuple"):
        BlackboardReference(
            board=root,
            key="message",
            shared=False,
            read_only=False,
            path=cast(Any, ["value"]),
        )
    with pytest.raises(ValueError, match="identifiers"):
        root.reference("message", path=("bad-name",))


@pytest.mark.asyncio
async def test_alias_binding_rejects_duplicates_cycles_and_cross_goal_refs() -> None:
    """Binding validation is atomic and rejects ambiguous or cyclic graphs."""
    loop = asyncio.get_running_loop()
    context = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
    root = context.blackboard
    first = root.for_scope(context.scope.create_child())
    second = root.for_scope(context.scope.create_child())

    first.bind_alias("alias", root.reference("value"))
    with pytest.raises(BlackboardAliasError, match="already bound"):
        first.bind_alias("alias", root.reference("other"))
    with pytest.raises(TypeError):
        first.bind_alias("bad", cast(Any, object()))

    with pytest.raises(BlackboardAliasError, match="cycle"):
        first.bind_alias("self", first.reference("self"))
    assert first.get("self", "missing") == "missing"

    first.bind_alias("to_second", second.reference("from_first"))
    with pytest.raises(BlackboardAliasError, match="cycle"):
        second.bind_alias("from_first", first.reference("to_second"))
    assert second.get("from_first", "missing") == "missing"

    other_context = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
    with pytest.raises(BlackboardScopeError):
        first.bind_alias("foreign", other_context.blackboard.reference("value"))


@pytest.mark.asyncio
async def test_alias_generation_check_and_final_commit_are_atomic() -> None:
    """Activation invalidation wins before any direct, shared, or alias commit."""
    loop = asyncio.get_running_loop()
    context = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
    root = context.blackboard
    child_scope = context.scope.create_child()
    child = root.for_scope(child_scope)
    grandchild = child.for_scope(child_scope.create_child())

    child.set("direct", 0)
    root.set_shared("shared", 0)
    root.set("target", 0)
    child.bind_alias("writable", root.reference("target"))
    grandchild.bind_alias("end", child.reference("writable"))

    def invalidated_write(
        writer: Callable[[object, Activation], None],
        read_value: Callable[[], object],
    ) -> None:
        token = child_scope.new_activation(label="racing-writer")
        started = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []
        replacement = _BlockingCopy(started, release, 99)

        def run() -> None:
            try:
                writer(replacement, token)
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=run)
        thread.start()
        assert started.wait(timeout=2.0)
        token.invalidate()
        release.set()
        thread.join(timeout=2.0)
        assert not thread.is_alive()
        assert len(errors) == 1
        assert isinstance(errors[0], ActivationClosedError)
        assert read_value() == 0

    invalidated_write(
        lambda value, token: child.set("direct", value, activation=token),
        lambda: child.get("direct"),
    )
    invalidated_write(
        lambda value, token: root.set_shared("shared", value, activation=token),
        lambda: root.get_shared("shared"),
    )
    invalidated_write(
        lambda value, token: grandchild.set("end", value, activation=token),
        lambda: root.get("target"),
    )

    stopped_scope = context.scope.create_child()
    stopped = root.for_scope(stopped_scope)
    stopped_token = stopped_scope.new_activation(label="stopped-writer")
    stopped.set("local", 1, activation=stopped_token)
    stopped.bind_alias("target_alias", root.reference("target"))
    stopped_scope.stop()
    with pytest.raises(ActivationClosedError):
        stopped.set("local", 2, activation=stopped_token)
    with pytest.raises(ActivationClosedError):
        root.set_shared("shared", 2, activation=stopped_token)
    with pytest.raises(ActivationClosedError):
        stopped.set("target_alias", 2, activation=stopped_token)
    assert stopped.get("local") == 1
    assert root.get_shared("shared") == 0
    assert root.get("target") == 0

    update_token = child_scope.new_activation(label="updating-writer")

    def invalidate_during_update(current: int) -> int:
        update_token.invalidate()
        return current + 1

    with pytest.raises(ActivationClosedError):
        grandchild.update("end", invalidate_during_update, activation=update_token)
    assert root.get("target") == 0
