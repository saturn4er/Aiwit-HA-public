"""Select entity: accuracy of the human detection.

The cloud accepts the change only from the account that owns the camera, so the entity is
disabled by default. A sensor shows the value in any case.
"""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import NN_SENS_LEVELS, nn_sens_level
from .coordinator import AiwitConfigEntry, AiwitCoordinator
from .entity import AiwitEntity, async_add_per_camera


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AiwitConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data.coordinator
    async_add_per_camera(
        entry,
        async_add_entities,
        lambda udid: [AiwitHumanoidSelect(coordinator, udid)],
    )


class AiwitHumanoidSelect(AiwitEntity, SelectEntity):
    """Accuracy of the human detection: the higher, the fewer clips."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False
    _attr_options = list(NN_SENS_LEVELS)

    def __init__(self, coordinator: AiwitCoordinator, udid: str) -> None:
        super().__init__(coordinator, udid, "humanoid_detection")

    @property
    def current_option(self) -> str | None:
        return nn_sens_level(self._dev.nn_sens)

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_set_human_detection(
            self._udid, level=NN_SENS_LEVELS[option]
        )
