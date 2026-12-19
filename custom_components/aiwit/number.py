"""Numbers: ring volume and how fast the camera reacts to motion."""

from __future__ import annotations

from dataclasses import replace
from functools import partial
import logging
from typing import Any

from homeassistant.components.number import (
    NumberExtraStoredData,
    NumberMode,
    RestoreNumber,
)
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import MOTION_DELAY_MAX, MOTION_DELAY_MIN
from .coordinator import AiwitConfigEntry, AiwitCoordinator
from .entity import AiwitEntity, async_add_per_camera
from .local.manager import LocalServer
from .motion import AiwitMotionEntity

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AiwitConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data = entry.runtime_data
    coordinator = data.coordinator

    def _create(udid: str) -> list[AiwitEntity]:
        local = data.local if udid == coordinator.local_udid else None
        return [
            AiwitRingVolume(coordinator, udid, local),
            AiwitMotionDelay(coordinator, udid, local),
        ]

    async_add_per_camera(entry, async_add_entities, _create)


class AiwitRingVolume(AiwitEntity, RestoreNumber):
    """Shows the volume that waits for the camera, or else the one it reported last."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.SLIDER
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_native_unit_of_measurement = PERCENTAGE

    def __init__(
        self, coordinator: AiwitCoordinator, udid: str, local: LocalServer | None
    ) -> None:
        super().__init__(coordinator, udid, "ring_volume_setting")
        self._local = local

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last and last.native_value is not None:
            self.coordinator.async_restore(
                self._udid, "ring_volume", int(last.native_value)
            )
        if self._local:
            self._local.restore_settings()

    @property
    def native_value(self) -> int | None:
        pending = self._local.pending_volume if self._local else None
        return self._dev.ring_volume if pending is None else pending

    @property
    def extra_restore_state_data(self) -> NumberExtraStoredData:
        """Store the confirmed volume: a restart discards a waiting one."""
        return replace(
            super().extra_restore_state_data, native_value=self._dev.ring_volume
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attributes = {"reported_volume": self._dev.ring_volume}
        if self._local:
            pending = self._local.pending_volume
            attributes["pending"] = pending is not None
            attributes["pending_volume"] = pending
        return attributes

    async def async_set_native_value(self, value: float) -> None:
        volume = int(value)
        try:
            if self._local:
                await self._local.async_set_ring_volume(volume)
            else:
                await self._async_set_through_cloud(volume)
        finally:
            self.async_write_ha_state()

    async def _async_set_through_cloud(self, volume: int) -> None:
        client = self.coordinator.client
        confirmed = await self.coordinator.async_change_ring_volume(
            self._udid,
            volume,
            partial(
                self.hass.async_add_executor_job,
                client.set_ring_volume,
                self._udid,
                volume,
            ),
        )
        if not confirmed:
            return
        # The cloud keeps its own copy, which the phone app shows.
        try:
            await self.hass.async_add_executor_job(
                client.update_properties_rest, self._udid, {"ring_volume": volume}
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("The cloud did not store the volume: %s", type(err).__name__)


class AiwitMotionDelay(AiwitMotionEntity, RestoreNumber):
    """How slowly the camera reacts to motion.

    With the motion detection off it holds the value for the next time it is turned on.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.SLIDER
    _attr_native_min_value = MOTION_DELAY_MIN
    _attr_native_max_value = MOTION_DELAY_MAX
    _attr_native_step = 1

    def __init__(
        self, coordinator: AiwitCoordinator, udid: str, local: LocalServer | None
    ) -> None:
        super().__init__(coordinator, udid, "motion_delay", local)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last and last.native_value is not None:
            self.coordinator.async_restore(
                self._udid, "motion_delay", int(last.native_value)
            )

    @property
    def native_value(self) -> int | None:
        return self._pending or self._dev.motion_delay

    @property
    def extra_restore_state_data(self) -> NumberExtraStoredData:
        """Store the confirmed delay: a restart discards a waiting one."""
        return replace(
            super().extra_restore_state_data, native_value=self._dev.motion_delay
        )

    async def async_set_native_value(self, value: float) -> None:
        if self._wanted_level == 0:
            self._dev.motion_delay = int(value)
            self.async_write_ha_state()
        else:
            await self._async_set_level(int(value))
