"""Sensors: battery, Wi-Fi, firmware, human detection and SD card."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfInformation,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import nn_sens_level
from .coordinator import AiwitConfigEntry, AiwitCoordinator, DeviceData
from .entity import AiwitEntity, async_add_per_camera


@dataclass(frozen=True, kw_only=True)
class AiwitSensorDescription(SensorEntityDescription):
    """A sensor and where its value comes from."""

    value: Callable[[DeviceData], int | str | None]
    attributes: Callable[[DeviceData], dict[str, Any]] | None = None
    # The field of DeviceData that keeps its last value over a restart: a sleeping camera
    # reports only when it wakes up.
    restore: str | None = None


def _firmware_attributes(dev: DeviceData) -> dict[str, Any]:
    found = {"mcu_ver": dev.mcu_ver, "mac": dev.mac, "led_mode": dev.led_mode}
    return {key: value for key, value in found.items() if value is not None}


SENSORS = (
    AiwitSensorDescription(
        key="battery",
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        value=lambda dev: dev.battery,
        restore="battery",
    ),
    AiwitSensorDescription(
        key="rssi",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda dev: dev.rssi,
        restore="rssi",
    ),
    AiwitSensorDescription(
        key="ssid",
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda dev: dev.ssid,
        restore="ssid",
    ),
    AiwitSensorDescription(
        key="nn_sens_level",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value=lambda dev: dev.nn_sens,
        attributes=lambda dev: {
            "label": nn_sens_level(dev.nn_sens) or "unknown",
            "human_detection": dev.nn_label,
        },
    ),
    AiwitSensorDescription(
        key="firmware",
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda dev: dev.firmware,
        attributes=_firmware_attributes,
        restore="firmware",
    ),
    AiwitSensorDescription(
        key="mcu_version",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value=lambda dev: dev.mcu_ver,
        restore="mcu_ver",
    ),
    AiwitSensorDescription(
        key="sd_size",
        device_class=SensorDeviceClass.DATA_SIZE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfInformation.MEBIBYTES,
        suggested_unit_of_measurement=UnitOfInformation.GIBIBYTES,
        suggested_display_precision=2,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda dev: dev.sd_size,
        restore="sd_size",
    ),
    AiwitSensorDescription(
        key="sd_free",
        device_class=SensorDeviceClass.DATA_SIZE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfInformation.MEBIBYTES,
        suggested_unit_of_measurement=UnitOfInformation.GIBIBYTES,
        suggested_display_precision=2,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda dev: dev.sd_free,
        restore="sd_free",
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AiwitConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data.coordinator
    async_add_per_camera(
        entry,
        async_add_entities,
        lambda udid: [
            AiwitSensor(coordinator, udid, description) for description in SENSORS
        ],
    )


class AiwitSensor(AiwitEntity, RestoreSensor):
    """A value that the camera reported."""

    entity_description: AiwitSensorDescription

    def __init__(
        self,
        coordinator: AiwitCoordinator,
        udid: str,
        description: AiwitSensorDescription,
    ) -> None:
        super().__init__(coordinator, udid, description.key)
        self.entity_description = description

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        field = self.entity_description.restore
        if field and (last := await self.async_get_last_sensor_data()):
            self.coordinator.async_restore(self._udid, field, last.native_value)

    @property
    def native_value(self) -> int | str | None:
        return self.entity_description.value(self._dev)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        attributes = self.entity_description.attributes
        return attributes(self._dev) if attributes else None
