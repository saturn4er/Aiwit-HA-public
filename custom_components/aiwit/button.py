"""Buttons: wake the camera for a report, fetch the latest picture, format the SD card."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import AiwitConfigEntry, AiwitCoordinator
from .entity import AiwitEntity, async_add_per_camera
from .local.manager import LocalServer


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AiwitConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data = entry.runtime_data
    coordinator = data.coordinator

    def _create(udid: str) -> list[AiwitEntity]:
        local = data.local if udid == coordinator.local_udid else None
        entities: list[AiwitEntity] = [AiwitFormatCardButton(coordinator, udid, local)]
        if data.local is None:
            entities += [
                AiwitRefreshButton(coordinator, udid),
                AiwitTestImageButton(coordinator, udid),
            ]
        return entities

    async_add_per_camera(entry, async_add_entities, _create)


class AiwitRefreshButton(AiwitEntity, ButtonEntity):
    """Wakes the doorbell so that it reports its battery, Wi-Fi and settings."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: AiwitCoordinator, udid: str) -> None:
        super().__init__(coordinator, udid, "refresh")

    async def async_press(self) -> None:
        await self.hass.async_add_executor_job(
            self.coordinator.refresh_device, self._udid
        )


class AiwitTestImageButton(AiwitEntity, ButtonEntity):
    """Fetches the latest thumbnail at once, without an event."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: AiwitCoordinator, udid: str) -> None:
        super().__init__(coordinator, udid, "test_image")

    async def async_press(self) -> None:
        await self.coordinator.async_request_thumbnail(self._udid)


class AiwitFormatCardButton(AiwitEntity, ButtonEntity):
    """Erases the SD card in the camera."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False

    def __init__(
        self, coordinator: AiwitCoordinator, udid: str, local: LocalServer | None
    ) -> None:
        super().__init__(coordinator, udid, "format_sd_card")
        self._local = local

    async def async_press(self) -> None:
        await self.coordinator.async_run(
            self._local.async_format_card()
            if self._local
            else self.coordinator.async_format_card_through_cloud(self._udid)
        )
