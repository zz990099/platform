"""Core-owned site device index implementing the DevKit device-host boundary."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from google.protobuf import message

from command_platform.devices.v1 import device_pb2
from command_platform_runtime import MetricsRegistry
from device_devkit import DeviceAdapter, DeviceInstance
from device_manager.errors import (
    DeviceIndexError,
    DeviceOwnershipError,
    DeviceSourceError,
    DeviceStateError,
)

type EventPublisher = Callable[[DeviceInstance, str, message.Message], None]
type StatePublisher = Callable[[DeviceInstance, device_pb2.DeviceState], None]


class DeviceIndex:
    """Maintain the single site index keyed by stable device_id."""

    def __init__(
        self,
        *,
        event_publisher: EventPublisher,
        state_publisher: StatePublisher,
        metrics: MetricsRegistry | None = None,
    ) -> None:
        self._devices: dict[str, DeviceInstance] = {}
        self._states: dict[str, device_pb2.DeviceState] = {}
        self._event_publisher = event_publisher
        self._state_publisher = state_publisher
        self._metrics = metrics

    @property
    def devices(self) -> tuple[DeviceInstance, ...]:
        """Return indexed device instances in first-registration order."""
        return tuple(self._devices.values())

    def get(self, device_id: str) -> DeviceInstance | None:
        """Return the registered device for one stable device_id, if known."""
        return self._devices.get(device_id)

    def get_state(self, device_id: str) -> device_pb2.DeviceState | None:
        """Return a defensive copy of the latest state snapshot, if any."""
        state = self._states.get(device_id)
        if state is None:
            return None
        copied = device_pb2.DeviceState()
        copied.CopyFrom(state)
        return copied

    def get_or_create_instance(
        self,
        *,
        adapter: DeviceAdapter[Any],
        device_id: str,
        factory: Callable[[], DeviceInstance],
    ) -> DeviceInstance:
        """Return the one site instance for device_id or construct and register it once."""
        existing = self._devices.get(device_id)
        if existing is not None:
            if existing.adapter is not adapter:
                raise DeviceOwnershipError(
                    device_id=device_id,
                    existing_adapter=existing.adapter.config_name,
                    incoming_adapter=adapter.config_name,
                )
            return existing
        instance = factory()
        if instance.adapter is not adapter:
            raise DeviceOwnershipError(
                device_id=device_id,
                existing_adapter=instance.adapter.config_name,
                incoming_adapter=adapter.config_name,
            )
        if instance.device_id != device_id:
            raise DeviceIndexError(
                f"device instance id {instance.device_id!r} does not match "
                f"registration id {device_id!r}"
            )
        self._devices[device_id] = instance
        return instance

    def publish_event(
        self,
        *,
        instance: DeviceInstance,
        uid: str,
        payload: message.Message,
    ) -> None:
        """Verify the source instance is this index entry before publishing."""
        registered = self._devices.get(instance.device_id)
        if registered is not instance:
            raise DeviceSourceError(device_id=instance.device_id, uid=uid)
        self._event_publisher(instance, uid, payload)

    def update_state(
        self,
        *,
        instance: DeviceInstance,
        state: device_pb2.DeviceState,
    ) -> None:
        """Retain one defensive snapshot copy, then publish devices/state LIVE."""
        if not isinstance(state, device_pb2.DeviceState):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("state must be a DeviceState message")
        registered = self._devices.get(instance.device_id)
        if registered is not instance:
            raise DeviceStateError(
                device_id=instance.device_id,
                detail="instance is not the registered device source",
            )
        if state.device_id != instance.device_id:
            raise DeviceStateError(
                device_id=instance.device_id,
                detail=f"state device_id {state.device_id!r} does not match source",
            )
        snapshot = device_pb2.DeviceState()
        snapshot.CopyFrom(state)
        self._states[instance.device_id] = snapshot
        published = device_pb2.DeviceState()
        published.CopyFrom(snapshot)
        self._state_publisher(instance, published)

    def record_metric(
        self,
        name: str,
        labels: Mapping[str, str] | None = None,
    ) -> None:
        """Record bounded adapter-side lifecycle counters on the host process registry."""
        if self._metrics is None:
            return
        if name == "mock_enqueue":
            self._metrics.inc(
                "command_platform_mock_enqueues_total",
                help="Mock operations synchronously enqueued",
            )
            return
        if name != "mock_stop":
            return
        raw_outcome = "" if labels is None else labels.get("outcome", "")
        outcome = (
            raw_outcome
            if raw_outcome in {"aborted", "canceled", "succeeded", "unconfirmed", "unknown"}
            else "unknown"
        )
        self._metrics.inc(
            "command_platform_mock_stops_total",
            help="Mock operation stop confirmation outcomes",
            labels={"outcome": outcome},
        )


__all__ = ["DeviceIndex", "EventPublisher", "StatePublisher"]
