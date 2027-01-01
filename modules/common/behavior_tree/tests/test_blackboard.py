"""Blackboard isolation, copy, concurrency, and activation tests."""

from __future__ import annotations

import asyncio
import inspect
import threading
import uuid
from typing import Any, cast

import pytest
from google.protobuf import wrappers_pb2

from command_platform_behavior_tree import (
    ActivationClosedError,
    Blackboard,
    BlackboardScopeError,
    ExecutionContext,
)

pytestmark = pytest.mark.unit


def test_blackboard_crud_defaults_and_validation() -> None:
    """Basic synchronous operations preserve caller-owned defaults and values."""
    blackboard = Blackboard()
    default = [1, 2]
    returned_default = cast(list[int], blackboard.get("missing", default))
    returned_default.append(3)
    assert default == [1, 2]
    with pytest.raises(KeyError):
        blackboard.get("missing")

    blackboard.set("value", 3)
    assert blackboard.exists("value")
    assert blackboard.get("value") == 3

    def add_four(current: int) -> int:
        return current + 4

    assert blackboard.update("value", add_four) == 7
    assert blackboard.get("value") == 7
    blackboard.delete("value")
    assert not blackboard.exists("value")
    with pytest.raises(KeyError):
        blackboard.delete("value")
    with pytest.raises(KeyError):
        blackboard.update("value", add_four)

    with pytest.raises(TypeError):
        blackboard.set(cast(Any, 1), "value")
    with pytest.raises(ValueError):
        blackboard.set("", "value")
    with pytest.raises(TypeError):
        blackboard.update("value", cast(Any, 3))


def test_blackboard_copies_lists_dicts_and_protobuf_messages() -> None:
    """Stored and returned mutable values never alias caller-visible objects."""
    blackboard = Blackboard()
    original = {"values": [1]}
    blackboard.set_shared("mapping", original)
    original["values"].append(2)
    first_read = cast(dict[str, list[int]], blackboard.get("mapping"))
    first_read["values"].append(3)
    assert blackboard.get("mapping") == {"values": [1]}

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
            for _ in range(200):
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
    assert blackboard.get("counter") == 1600


def test_failed_or_async_update_commits_nothing() -> None:
    """Updater exceptions and accidental coroutines leave the stored value intact."""
    blackboard = Blackboard()
    blackboard.set("items", [1])

    def mutate_then_fail(current: list[int]) -> list[int]:
        current.append(2)
        raise RuntimeError("no commit")

    with pytest.raises(RuntimeError, match="no commit"):
        blackboard.update("items", mutate_then_fail)
    assert blackboard.get("items") == [1]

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
    unrelated_context = ExecutionContext(
        goal_id=uuid.uuid4(),
        loop=asyncio.get_running_loop(),
    )
    with pytest.raises(BlackboardScopeError):
        standalone.set(
            "value",
            1,
            activation=unrelated_context.scope.new_activation(),
        )


@pytest.mark.asyncio
async def test_two_goals_isolate_same_key_and_mutable_message() -> None:
    """Independent Goals with the same key never share storage or mutable objects."""
    loop = asyncio.get_running_loop()
    first = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
    second = ExecutionContext(goal_id=uuid.uuid4(), loop=loop)
    first_message = wrappers_pb2.StringValue(value="first")
    second_message = wrappers_pb2.StringValue(value="second")
    first.blackboard.set("same", first_message)
    second.blackboard.set("same", second_message)
    first_message.value = "mutated"
    second_message.value = "mutated"

    assert cast(wrappers_pb2.StringValue, first.blackboard.get("same")).value == "first"
    assert cast(wrappers_pb2.StringValue, second.blackboard.get("same")).value == "second"

    def replace_first(current: wrappers_pb2.StringValue) -> wrappers_pb2.StringValue:
        return wrappers_pb2.StringValue(value=f"{current.value}-updated")

    assert (
        first.blackboard.update(
            "same",
            replace_first,
        ).value
        == "first-updated"
    )
    assert cast(wrappers_pb2.StringValue, second.blackboard.get("same")).value == "second"
