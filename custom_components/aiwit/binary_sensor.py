"""Binary sensors: ring, motion, charging and the connection of the camera."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import AiwitConfigEntry, AiwitCoordinator, DeviceData
from .entity import AiwitEntity, async_add_per_camera


@dataclass(frozen=True, kw_only=True)
class AiwitBinarySensorDescription(BinarySensorEntityDescription):
    """A binary sensor and where its value comes from."""

    value: Callable[[DeviceData], bool | None]


BINARY_SENSORS = (
    AiwitBinarySensorDescription(key="ring", value=lambda dev: dev.ring),
    AiwitBinarySensorDescription(
        key="motion",
        device_class=BinarySensorDeviceClass.MOTION,
        value=lambda dev: dev.motion,
    ),
    AiwitBinarySensorDescription(
        key="charging",
        device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
        value=lambda dev: dev.charging,
    ),
)
CONNECTION = AiwitBinarySensorDescription(
    key="online",
    translation_key="connection",
    device_class=BinarySensorDeviceClass.CONNECTIVITY,
    entity_category=EntityCategory.DIAGNOSTIC,
    value=lambda dev: dev.online,
)
# Without the cloud the camera is connected only while it is awake.
AWAKE = AiwitBinarySensorDescription(
    key="online",
    translation_key="awake",
    entity_category=EntityCategory.DIAGNOSTIC,
    value=lambda dev: dev.online,
)
REACHABLE = AiwitBinarySensorDescription(
    key="reachable",
    translation_key="connection",
    device_class=BinarySensorDeviceClass.CONNECTIVITY,
    entity_category=EntityCategory.DIAGNOSTIC,
    value=lambda dev: dev.reachable,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AiwitConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data.coordinator

    def _create(udid: str) -> list[AiwitBinarySensor]:
        is_local = udid == coordinator.local_udid
        connection = (AWAKE, REACHABLE) if is_local else (CONNECTION,)
        return [
            AiwitBinarySensor(coordinator, udid, description)
            for description in (*BINARY_SENSORS, *connection)
        ]

    async_add_per_camera(entry, async_add_entities, _create)


class AiwitBinarySensor(AiwitEntity, BinarySensorEntity):
    """A state of the camera."""

    entity_description: AiwitBinarySensorDescription

    def __init__(
        self,
        coordinator: AiwitCoordinator,
        udid: str,
        description: AiwitBinarySensorDescription,
    ) -> None:
        super().__init__(
            coordinator, udid, description.key, description.translation_key
        )
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        return self.entity_description.value(self._dev)
