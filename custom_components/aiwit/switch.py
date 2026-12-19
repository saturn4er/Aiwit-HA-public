"""Switches: motion and human detection."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity

from .const import MOTION_DELAY_MIN
from .coordinator import AiwitConfigEntry, AiwitCoordinator
from .entity import AiwitEntity, async_add_per_camera
from .local.manager import LocalServer
from .motion import AiwitMotionEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AiwitConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data = entry.runtime_data
    coordinator = data.coordinator

    def _create(udid: str) -> list[AiwitEntity]:
        local = data.local if udid == coordinator.local_udid else None
        entities: list[AiwitEntity] = [AiwitMotionSwitch(coordinator, udid, local)]
        if data.local is None:
            entities.append(AiwitHumanDetectionSwitch(coordinator, udid))
        return entities

    async_add_per_camera(entry, async_add_entities, _create)


class AiwitMotionSwitch(AiwitMotionEntity, SwitchEntity, RestoreEntity):
    """Motion detection: the change that waits for the camera, or else its last report."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self, coordinator: AiwitCoordinator, udid: str, local: LocalServer | None
    ) -> None:
        super().__init__(coordinator, udid, "motion_detection", local)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if last := await self.async_get_last_extra_data():
            level = last.as_dict().get("level")
            self.coordinator.async_restore(self._udid, "pir_level", level)
        if self._local:
            self._local.restore_settings()

    @property
    def extra_restore_state_data(self) -> RestoredExtraData:
        return RestoredExtraData({"level": self._dev.pir_level})

    @property
    def is_on(self) -> bool | None:
        level = self._wanted_level
        return None if level is None else level > 0

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_set_level(
            self._wanted_level or self._dev.motion_delay or MOTION_DELAY_MIN
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        if self._pending:
            self._dev.motion_delay = self._pending
        await self._async_set_level(0)


class AiwitHumanDetectionSwitch(AiwitEntity, SwitchEntity):
    """Human detection; only the account that owns the camera can change it.

    A select entity holds its accuracy.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: AiwitCoordinator, udid: str) -> None:
        super().__init__(coordinator, udid, "human_detection")

    @property
    def is_on(self) -> bool | None:
        return self._dev.nn_label

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_human_detection(self._udid, enabled=True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_human_detection(self._udid, enabled=False)
