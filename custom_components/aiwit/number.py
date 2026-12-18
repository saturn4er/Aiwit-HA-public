"""Ring volume of the doorbell."""

from __future__ import annotations

from functools import partial
import logging
from typing import Any

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import AiwitCoordinator
from .local.manager import LocalServer

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator: AiwitCoordinator = data["coordinator"]
    local: LocalServer | None = data["local"]
    known: set[str] = set()

    @callback
    def _add_for_devices() -> None:
        new = [udid for udid in coordinator.devices if udid not in known]
        known.update(new)
        async_add_entities(
            AiwitRingVolume(
                coordinator, udid, local if udid == coordinator.local_udid else None
            )
            for udid in new
        )

    entry.async_on_unload(coordinator.async_add_listener(_add_for_devices))
    _add_for_devices()


class AiwitRingVolume(CoordinatorEntity[AiwitCoordinator], NumberEntity):
    """Shows the volume that the camera reported last, not the requested one."""

    _attr_has_entity_name = True
    _attr_name = "Ring volume"
    _attr_icon = "mdi:volume-high"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.SLIDER
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_native_unit_of_measurement = PERCENTAGE

    def __init__(
        self, coordinator: AiwitCoordinator, udid: str, local: LocalServer | None
    ) -> None:
        super().__init__(coordinator)
        self._udid = udid
        self._local = local
        self._attr_unique_id = f"{udid}_ring_volume_setting"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, udid)},
            name=f"Aiwit {udid[-8:]}",
            manufacturer="Aiwit",
            model="Doorbell",
        )

    @property
    def native_value(self) -> int | None:
        device = self.coordinator.devices.get(self._udid)
        return device.ring_volume if device else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self._local is None:
            return None
        return {"pending_volume": self._local.pending_volume}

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
            _LOGGER.debug("The cloud did not store the volume: %s", err)
