"""Core-owned site device index implementing the DevKit device-host boundary."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from google.protobuf import message

from device_devkit import DeviceAdapter, DeviceInstance
from device_manager.errors import (
    DeviceIndexError,
    DeviceOwnershipError,
    DeviceSourceError,
)

type EventPublisher = Callable[[DeviceInstance, str, message.Message], None]


class DeviceIndex:
    """Maintain the single site index keyed by stable device_id."""

    def __init__(self, *, event_publisher: EventPublisher) -> None:
        self._devices: dict[str, DeviceInstance] = {}
        self._event_publisher = event_publisher

    @property
    def devices(self) -> tuple[DeviceInstance, ...]:
        """Return indexed device instances in first-registration order."""
        return tuple(self._devices.values())

    def get(self, device_id: str) -> DeviceInstance | None:
        """Return the registered device for one stable device_id, if known."""
        return self._devices.get(device_id)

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


__all__ = ["DeviceIndex", "EventPublisher"]
