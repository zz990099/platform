"""Typed ActionClient, accepted Goal handles, and explicit result waiting."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from types import TracebackType
from typing import NoReturn, Self
from uuid import UUID, uuid4

import zenoh
from google.protobuf import message

from command_platform_sdk.action import Outcome
from command_platform_sdk.action_state_machine import is_terminal_status
from command_platform_sdk.callbacks import require_sync_callback
from command_platform_sdk.live import LiveRouter
from command_platform_sdk.node import NodeClosedError, SessionClosedError
from command_platform_sdk.platform.contract.v1 import action_pb2, error_pb2
from command_platform_sdk.query_transport import (
    MAX_CAPTURED_REPLIES,
    NATIVE_QUERY_TIMEOUT_SECONDS,
    NativeReplyCollector,
    RawReply,
    querier_matches,
)
from command_platform_sdk.spec import ActionSpec
from command_platform_sdk.uid import action_endpoints, validate_uid


class ActionCallError(RuntimeError):
    """Base error for a failed Action query or result wait."""

    def __init__(
        self,
        message_text: str,
        *,
        code: error_pb2.ErrorCode = error_pb2.ERROR_CODE_UNSPECIFIED,
        reason: str = "",
        visible_replies: int = 0,
        result_unknown: bool = False,
    ) -> None:
        super().__init__(message_text)
        self.code = code
        self.reason = reason
        self.visible_replies = visible_replies
        self.result_unknown = result_unknown


class SubmissionUnknown(ActionCallError):
    """Raised when a Goal submission could not be confirmed."""

    def __init__(
        self,
        *,
        reason: str = "NO_RESPONSE",
        visible_replies: int = 0,
        code: error_pb2.ErrorCode = error_pb2.ERROR_CODE_TIMEOUT,
    ) -> None:
        super().__init__(
            "action submission outcome is unknown",
            code=code,
            reason=reason,
            visible_replies=visible_replies,
            result_unknown=True,
        )


class ActionNotAcceptedError(RuntimeError):
    """Raised when result or cancel is requested on an unaccepted GoalHandle."""


class ActionResultTimeoutError(ActionCallError):
    """Raised when one explicit result wait ends without a terminal result."""

    def __init__(
        self,
        *,
        reason: str = "NO_RESPONSE",
        visible_replies: int = 0,
    ) -> None:
        super().__init__(
            "action result wait ended before a terminal result",
            code=error_pb2.ERROR_CODE_TIMEOUT,
            reason=reason,
            visible_replies=visible_replies,
            result_unknown=True,
        )


class ActionCancelTimeoutError(ActionCallError):
    """Raised when a cancel query ends without a definitive cancel decision."""

    def __init__(
        self,
        *,
        reason: str = "NO_RESPONSE",
        visible_replies: int = 0,
    ) -> None:
        super().__init__(
            "action cancel outcome is unknown",
            code=error_pb2.ERROR_CODE_TIMEOUT,
            reason=reason,
            visible_replies=visible_replies,
            result_unknown=True,
        )


class ActionUnavailableError(ActionCallError):
    """Raised when no Action provider is visible for an accepted handle call."""

    def __init__(self) -> None:
        super().__init__(
            "no matching action provider is available",
            code=error_pb2.ERROR_CODE_UNAVAILABLE,
            reason="NO_MATCHING_ACTION",
            visible_replies=0,
            result_unknown=True,
        )


class ActionUnknownGoalError(ActionCallError):
    """Raised when get_result or cancel reports an unknown or expired Goal."""

    def __init__(self, error: error_pb2.Error) -> None:
        self.error = error
        super().__init__(
            error.message or error.reason or "action goal is unknown or expired",
            code=error_pb2.ERROR_CODE_UNKNOWN_GOAL,
            reason=error.reason or "UNKNOWN_GOAL",
            visible_replies=1,
            result_unknown=False,
        )


class ActionServerError(ActionCallError):
    """Raised when the remote Action endpoint returns a structured Error."""

    def __init__(self, error: error_pb2.Error, *, visible_replies: int = 1) -> None:
        self.error = error
        super().__init__(
            error.message or error.reason or f"action endpoint rejected the call ({error.code})",
            code=error.code,
            reason=error.reason,
            visible_replies=visible_replies,
            result_unknown=False,
        )


class ActionMultipleRepliesError(ActionCallError):
    """Raised when one Action query receives more than one visible reply."""

    def __init__(self, *, visible_replies: int) -> None:
        super().__init__(
            f"action query received {visible_replies} visible replies; expected exactly one",
            reason="MULTIPLE_REPLIES",
            visible_replies=visible_replies,
            result_unknown=True,
        )


class ActionProtocolError(ActionCallError):
    """Raised when an Action reply violates the bound contract or encoding."""

    def __init__(self, reason: str, *, visible_replies: int = 0) -> None:
        super().__init__(
            f"action reply violated the wire protocol: {reason}",
            reason=reason,
            visible_replies=visible_replies,
            result_unknown=True,
        )


class _QueryUnavailable(Exception):
    pass


class _QueryTimeout(Exception):
    def __init__(self, visible_replies: int) -> None:
        self.visible_replies = visible_replies


class _QuerySendFailed(Exception):
    def __init__(self, cause: Exception) -> None:
        self.cause = cause


@dataclass(eq=False)
class _ActiveActionCall:
    """One in-flight client query used for cancellation and shutdown cleanup."""

    token: zenoh.CancellationToken
    reader: asyncio.Task[list[RawReply]]


@dataclass(eq=False)
class _RouteState[GoalT: message.Message, FeedbackT: message.Message, ResultT: message.Message]:
    """Client-side temporary LIVE routing state for one submission attempt."""

    handle: GoalHandle[GoalT, FeedbackT, ResultT]
    feedback: Callable[[FeedbackT], None] | None


def _require_timeout(timeout: object) -> float:
    """Require a positive finite timeout in seconds."""
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise TypeError("timeout must be a positive finite number")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be a positive finite number")
    return float(timeout)


class GoalHandle[
    GoalT: message.Message,
    FeedbackT: message.Message,
    ResultT: message.Message,
]:
    """Client view of one submission decision and, when accepted, one Goal."""

    __slots__ = (
        "_accepted",
        "_client",
        "_decision",
        "_goal_id",
        "_reason",
        "_revision",
        "_status",
    )

    def __init__(
        self,
        client: ActionClient[GoalT, FeedbackT, ResultT],
        goal_id: UUID,
    ) -> None:
        self._client = client
        self._goal_id = goal_id
        self._accepted = False
        self._decision = action_pb2.SUBMIT_DECISION_UNSPECIFIED
        self._reason = ""
        self._status: action_pb2.GoalStatus | None = None
        self._revision = 0

    @property
    def goal_id(self) -> UUID:
        """Return the UUID generated for this submission attempt."""
        return self._goal_id

    @property
    def accepted(self) -> bool:
        """Return whether the server explicitly accepted this Goal."""
        return self._accepted

    @property
    def decision(self) -> action_pb2.SubmitDecision:
        """Return the definitive server admission decision."""
        return self._decision

    @property
    def reason(self) -> str:
        """Return the server admission or rejection reason."""
        return self._reason

    @property
    def status(self) -> action_pb2.GoalStatus | None:
        """Return the latest observed Goal status, if accepted."""
        return self._status

    @property
    def revision(self) -> int:
        """Return the latest observed status revision."""
        return self._revision

    async def result(self, *, timeout: float) -> Outcome[ResultT]:
        """Send one explicit get_result wait for this accepted Goal."""
        if not self._accepted:
            raise ActionNotAcceptedError(
                "result() is available only for an explicitly accepted Goal"
            )
        return await self._client._get_result(  # pyright: ignore[reportPrivateUsage]
            self,
            timeout=timeout,
        )

    async def cancel(self, *, timeout: float = 2.0) -> action_pb2.CancelReply:
        """Send one cancel request; the reply only reports the cancel decision."""
        if not self._accepted:
            raise ActionNotAcceptedError(
                "cancel() is available only for an explicitly accepted Goal"
            )
        return await self._client._cancel_goal(  # pyright: ignore[reportPrivateUsage]
            self,
            timeout=timeout,
        )

    def _apply_submit_reply(self, reply: action_pb2.SubmitReply) -> None:
        self._decision = reply.decision
        self._reason = reply.reason
        if reply.decision == action_pb2.SUBMIT_DECISION_ACCEPTED:
            self._accepted = True
            self._status = action_pb2.GOAL_STATUS_ACCEPTED
            self._revision = 1

    def _apply_status(self, event: action_pb2.StatusEvent) -> None:
        if (
            not self._accepted
            or self._status is None
            or is_terminal_status(self._status)
            or event.revision <= self._revision
        ):
            return
        self._status = event.status
        self._revision = event.revision

    def _apply_terminal_status(self, status: action_pb2.GoalStatus) -> None:
        self._status = status


class ActionClient[
    GoalT: message.Message,
    FeedbackT: message.Message,
    ResultT: message.Message,
]:
    """A Node-owned typed ActionClient with no public by-ID operations."""

    def __init__(
        self,
        *,
        session: zenoh.Session,
        uid: str,
        spec: ActionSpec[GoalT, FeedbackT, ResultT],
        feedback_router: LiveRouter[action_pb2.FeedbackEvent],
        status_router: LiveRouter[action_pb2.StatusEvent],
    ) -> None:
        if not isinstance(spec, ActionSpec):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("spec must be an ActionSpec")
        self._uid = validate_uid(uid)
        endpoints = action_endpoints(self._uid)
        if feedback_router.uid != endpoints.feedback or status_router.uid != endpoints.status:
            raise ValueError("LIVE routers do not match the Action client UID")
        if session.is_closed():  # pyright: ignore[reportUnknownMemberType]
            raise SessionClosedError(
                f"cannot construct ActionClient {self._uid!r} with a closed Zenoh Session"
            )
        self._spec = spec
        self._session = session
        self._feedback_router = feedback_router
        self._status_router = status_router
        self._closed = False
        self._active_calls: list[_ActiveActionCall] = []
        self._routes: dict[UUID, _RouteState[GoalT, FeedbackT, ResultT]] = {}

        declared: list[zenoh.Querier] = []
        try:
            for endpoint in (
                endpoints.submit,
                endpoints.cancel,
                endpoints.get_result,
            ):
                declared.append(
                    session.declare_querier(
                        endpoint,
                        target=zenoh.QueryTarget.ALL,
                        consolidation=zenoh.ConsolidationMode.NONE,
                        timeout=NATIVE_QUERY_TIMEOUT_SECONDS,
                    )
                )
        except BaseException:
            for querier in reversed(declared):
                with suppress(zenoh.ZError):
                    querier.undeclare()  # pyright: ignore[reportUnknownMemberType]
            raise
        self._submit_querier = declared[0]
        self._cancel_querier = declared[1]
        self._get_result_querier = declared[2]

    @property
    def uid(self) -> str:
        """Return the concrete Action UID."""
        return self._uid

    @property
    def spec(self) -> ActionSpec[GoalT, FeedbackT, ResultT]:
        """Return the validated Action binding."""
        return self._spec

    @property
    def is_closed(self) -> bool:
        """Return whether this client has released its native entities."""
        return self._closed

    @property
    def is_matching(self) -> bool:
        """Return whether the submit Queryable is currently visible."""
        return not self._closed and querier_matches(self._submit_querier)

    @property
    def active_route_count(self) -> int:
        """Return the number of active temporary LIVE routes."""
        return len(self._routes)

    @property
    def active_call_count(self) -> int:
        """Return the number of in-flight native client queries."""
        return len(self._active_calls)

    def _require_open(self) -> None:
        if self._closed:
            raise NodeClosedError(f"action client {self._uid!r} is closed")
        if self._session.is_closed():  # pyright: ignore[reportUnknownMemberType]
            raise SessionClosedError(f"action client {self._uid!r} uses a closed Zenoh Session")

    async def send_goal(
        self,
        goal: GoalT,
        *,
        feedback: Callable[[FeedbackT], None] | None = None,
        timeout: float,
    ) -> GoalHandle[GoalT, FeedbackT, ResultT]:
        """Register temporary routes, submit once, and return the decision handle."""
        self._require_open()
        timeout_s = _require_timeout(timeout)
        if not isinstance(goal, self._spec.goal_type):
            raise TypeError(
                f"action client {self._uid!r} expects "
                f"{self._spec.goal_type.__name__}, got {type(goal).__name__}"
            )
        if feedback is not None:
            require_sync_callback(feedback, label="feedback callback")

        goal_id = uuid4()
        handle = GoalHandle(self, goal_id)
        state = _RouteState(handle=handle, feedback=feedback)
        try:
            self._register_routes(state)
            request = action_pb2.SubmitRequest(
                goal_id=str(goal_id),
                contract=self._spec.contract,
                payload=goal.SerializeToString(),
            ).SerializeToString()
            try:
                raw_replies = await self._query_once(
                    self._submit_querier,
                    request,
                    timeout_s,
                )
            except _QueryUnavailable:
                raise SubmissionUnknown(
                    reason="NO_MATCHING_ACTION",
                    code=error_pb2.ERROR_CODE_UNAVAILABLE,
                ) from None
            except _QueryTimeout as timeout_error:
                raise SubmissionUnknown(
                    reason="TIMEOUT",
                    visible_replies=timeout_error.visible_replies,
                ) from None
            except _QuerySendFailed as send_error:
                raise SubmissionUnknown(
                    reason="QUERY_ERROR",
                    code=error_pb2.ERROR_CODE_UNSPECIFIED,
                ) from send_error

            raw = self._select_single_reply(
                raw_replies,
                empty_error=lambda: SubmissionUnknown(reason="NO_RESPONSE"),
                native_timeout_error=lambda: SubmissionUnknown(reason="NATIVE_TIMEOUT"),
            )
            try:
                reply = action_pb2.SubmitReply.FromString(raw.payload)
            except message.DecodeError:
                raise ActionProtocolError(
                    "INVALID_RESPONSE",
                    visible_replies=1,
                ) from None
            if reply.decision not in (
                action_pb2.SUBMIT_DECISION_ACCEPTED,
                action_pb2.SUBMIT_DECISION_REJECTED,
                action_pb2.SUBMIT_DECISION_BUSY,
                action_pb2.SUBMIT_DECISION_GOAL_CONFLICT,
            ):
                raise ActionProtocolError(
                    "INVALID_SUBMIT_DECISION",
                    visible_replies=1,
                )
            handle._apply_submit_reply(reply)  # pyright: ignore[reportPrivateUsage]
            if not handle.accepted:
                self._unregister_routes(goal_id)
            return handle
        except BaseException:
            self._unregister_routes(goal_id)
            raise

    async def _get_result(
        self,
        handle: GoalHandle[GoalT, FeedbackT, ResultT],
        *,
        timeout: float,
    ) -> Outcome[ResultT]:
        self._require_open()
        timeout_s = _require_timeout(timeout)
        request = action_pb2.GetResultRequest(
            goal_id=str(handle.goal_id),
            contract=self._spec.contract,
        ).SerializeToString()
        try:
            raw_replies = await self._query_once(
                self._get_result_querier,
                request,
                timeout_s,
            )
        except _QueryUnavailable:
            raise ActionUnavailableError() from None
        except _QueryTimeout as timeout_error:
            raise ActionResultTimeoutError(
                reason="TIMEOUT",
                visible_replies=timeout_error.visible_replies,
            ) from None
        except _QuerySendFailed as send_error:
            raise ActionResultTimeoutError(reason="QUERY_ERROR") from send_error

        try:
            raw = self._select_single_reply(
                raw_replies,
                empty_error=lambda: ActionResultTimeoutError(reason="NO_RESPONSE"),
                native_timeout_error=lambda: ActionResultTimeoutError(reason="NATIVE_TIMEOUT"),
            )
            try:
                reply = action_pb2.GetResultReply.FromString(raw.payload)
            except message.DecodeError:
                raise ActionProtocolError(
                    "INVALID_RESPONSE",
                    visible_replies=1,
                ) from None
            outcome_kind = reply.WhichOneof("outcome")
            if outcome_kind == "error":
                self._raise_action_error(reply.error)
            if outcome_kind != "result":
                raise ActionProtocolError(
                    "INVALID_GET_RESULT_REPLY",
                    visible_replies=1,
                )
            outcome = self._decode_goal_result(reply.result)
        except ActionUnknownGoalError:
            self._unregister_routes(handle.goal_id)
            raise
        handle._apply_terminal_status(  # pyright: ignore[reportPrivateUsage]
            outcome.status
        )
        self._unregister_routes(handle.goal_id)
        return outcome

    async def _cancel_goal(
        self,
        handle: GoalHandle[GoalT, FeedbackT, ResultT],
        *,
        timeout: float,
    ) -> action_pb2.CancelReply:
        self._require_open()
        timeout_s = _require_timeout(timeout)
        request = action_pb2.CancelRequest(
            goal_id=str(handle.goal_id),
            contract=self._spec.contract,
        ).SerializeToString()
        try:
            raw_replies = await self._query_once(
                self._cancel_querier,
                request,
                timeout_s,
            )
        except _QueryUnavailable:
            raise ActionUnavailableError() from None
        except _QueryTimeout as timeout_error:
            raise ActionCancelTimeoutError(
                reason="TIMEOUT",
                visible_replies=timeout_error.visible_replies,
            ) from None
        except _QuerySendFailed as send_error:
            raise ActionCancelTimeoutError(reason="QUERY_ERROR") from send_error

        try:
            raw = self._select_single_reply(
                raw_replies,
                empty_error=lambda: ActionCancelTimeoutError(reason="NO_RESPONSE"),
                native_timeout_error=lambda: ActionCancelTimeoutError(reason="NATIVE_TIMEOUT"),
            )
            try:
                reply = action_pb2.CancelReply.FromString(raw.payload)
            except message.DecodeError:
                raise ActionProtocolError(
                    "INVALID_RESPONSE",
                    visible_replies=1,
                ) from None
            if reply.decision not in (
                action_pb2.CANCEL_DECISION_ACCEPTED,
                action_pb2.CANCEL_DECISION_DENIED,
                action_pb2.CANCEL_DECISION_UNKNOWN_GOAL,
            ):
                raise ActionProtocolError(
                    "INVALID_CANCEL_DECISION",
                    visible_replies=1,
                )
        except ActionUnknownGoalError:
            self._unregister_routes(handle.goal_id)
            raise
        if reply.decision == action_pb2.CANCEL_DECISION_UNKNOWN_GOAL:
            self._unregister_routes(handle.goal_id)
        return reply

    async def _query_once(
        self,
        native: zenoh.Querier,
        payload: bytes,
        timeout: float,
    ) -> list[RawReply]:
        self._require_open()
        if not querier_matches(native):
            raise _QueryUnavailable()

        token = zenoh.CancellationToken()
        collector = NativeReplyCollector(
            loop=asyncio.get_running_loop(),
            token=token,
            max_replies=MAX_CAPTURED_REPLIES,
        )
        try:
            native.get(
                handler=collector.handler,
                payload=payload,
                cancellation_token=token,  # pyright: ignore[reportArgumentType]
            )
        except zenoh.ZError as exc:
            token.cancel()  # pyright: ignore[reportUnknownMemberType]
            raise _QuerySendFailed(exc) from exc

        reader = asyncio.create_task(collector.wait())
        active = _ActiveActionCall(token=token, reader=reader)
        self._active_calls.append(active)
        try:
            try:
                raw_replies = await asyncio.wait_for(
                    asyncio.shield(reader),
                    timeout=timeout,
                )
            except TimeoutError:
                token.cancel()  # pyright: ignore[reportUnknownMemberType]
                raw_replies = await reader
                if self._closed:
                    raise NodeClosedError(f"action client {self._uid!r} is closed") from None
                raise _QueryTimeout(len(raw_replies)) from None
            except asyncio.CancelledError:
                token.cancel()  # pyright: ignore[reportUnknownMemberType]
                with suppress(asyncio.CancelledError):
                    await asyncio.shield(reader)
                raise
            if self._closed:
                raise NodeClosedError(f"action client {self._uid!r} is closed")
            return raw_replies
        finally:
            with suppress(ValueError):
                self._active_calls.remove(active)
            token.cancel()  # pyright: ignore[reportUnknownMemberType]

    def _select_single_reply(
        self,
        raw_replies: list[RawReply],
        *,
        empty_error: Callable[[], ActionCallError],
        native_timeout_error: Callable[[], ActionCallError],
    ) -> RawReply:
        count = len(raw_replies)
        if count == 0:
            raise empty_error()
        if count > 1:
            raise ActionMultipleRepliesError(visible_replies=count)
        raw = raw_replies[0]
        if not raw.ok:
            self._raise_remote_error(
                raw.payload,
                timeout_error=native_timeout_error,
            )
        if not raw.is_put:
            raise ActionProtocolError("NON_PUT_REPLY", visible_replies=1)
        return raw

    def _raise_remote_error(
        self,
        payload: bytes,
        *,
        timeout_error: Callable[[], ActionCallError],
    ) -> NoReturn:
        if payload.strip().lower() == b"timeout":
            raise timeout_error()
        try:
            error = error_pb2.Error.FromString(payload)
        except message.DecodeError:
            raise ActionProtocolError(
                "INVALID_ERROR_PAYLOAD",
                visible_replies=1,
            ) from None
        self._raise_action_error(error)

    def _raise_action_error(self, error: error_pb2.Error) -> NoReturn:
        if error.code == error_pb2.ERROR_CODE_UNKNOWN_GOAL:
            raise ActionUnknownGoalError(error)
        raise ActionServerError(error)

    def _decode_goal_result(self, result: action_pb2.GoalResult) -> Outcome[ResultT]:
        if not is_terminal_status(result.status):
            raise ActionProtocolError("NON_TERMINAL_RESULT", visible_replies=1)
        decoded: ResultT | None = None
        if result.status == action_pb2.GOAL_STATUS_SUCCEEDED:
            if not result.HasField("result"):
                raise ActionProtocolError("MISSING_RESULT", visible_replies=1)
            decoded = self._decode_result_payload(result.result)
        elif result.HasField("result"):
            decoded = self._decode_result_payload(result.result)
        return Outcome(
            status=result.status,
            reason=result.reason,
            result=decoded,
            stop_reason=result.stop_reason or None,
        )

    def _decode_result_payload(self, payload: bytes) -> ResultT:
        try:
            return self._spec.result_type.FromString(payload)
        except message.DecodeError:
            raise ActionProtocolError("INVALID_RESULT", visible_replies=1) from None

    def _register_routes(
        self,
        state: _RouteState[GoalT, FeedbackT, ResultT],
    ) -> None:
        goal_id = state.handle.goal_id

        def on_feedback(event: action_pb2.FeedbackEvent) -> None:
            self._on_feedback(state, event)

        def on_status(event: action_pb2.StatusEvent) -> None:
            self._on_status(state, event)

        self._feedback_router.register(str(goal_id), on_feedback)
        try:
            self._status_router.register(str(goal_id), on_status)
        except BaseException:
            self._feedback_router.unregister(str(goal_id))
            raise
        self._routes[goal_id] = state

    def _unregister_routes(self, goal_id: UUID) -> None:
        state = self._routes.pop(goal_id, None)
        if state is None:
            return
        self._feedback_router.unregister(str(goal_id))
        self._status_router.unregister(str(goal_id))

    def _on_feedback(
        self,
        state: _RouteState[GoalT, FeedbackT, ResultT],
        event: action_pb2.FeedbackEvent,
    ) -> None:
        if not state.handle.accepted or self._routes.get(state.handle.goal_id) is not state:
            return
        if state.feedback is None:
            return
        try:
            feedback = self._spec.feedback_type.FromString(event.payload)
        except message.DecodeError:
            return
        state.feedback(feedback)

    def _on_status(
        self,
        state: _RouteState[GoalT, FeedbackT, ResultT],
        event: action_pb2.StatusEvent,
    ) -> None:
        if self._routes.get(state.handle.goal_id) is not state:
            return
        state.handle._apply_status(event)  # pyright: ignore[reportPrivateUsage]

    async def close(self) -> None:
        """Release local waits, routes, subscriptions, and Queriers without remote cancel."""
        if self._closed:
            return
        self._closed = True
        active = list(self._active_calls)
        for call in active:
            call.token.cancel()  # pyright: ignore[reportUnknownMemberType]
        try:
            for querier in (
                self._get_result_querier,
                self._cancel_querier,
                self._submit_querier,
            ):
                with suppress(zenoh.ZError):
                    querier.undeclare()  # pyright: ignore[reportUnknownMemberType]
        finally:
            readers = [call.reader for call in active]
            if readers:
                await asyncio.gather(*readers, return_exceptions=True)
            self._active_calls.clear()
            for goal_id in list(self._routes):
                self._unregister_routes(goal_id)
            self._feedback_router.close()
            self._status_router.close()

    async def __aenter__(self) -> Self:
        self._require_open()
        return self

    async def __aexit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        await self.close()
